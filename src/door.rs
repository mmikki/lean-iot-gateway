//! Who may come in at the devices' port, which is open to the internet: docs/device-port.md says why.
//! Places and handshakes are shared by address, so that one stranger only gets in their own way.

use crate::tls::Pace;
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::net::IpAddr;
use std::sync::{Arc, Mutex, MutexGuard};
use tokio::sync::Notify;

/// Connections whose CONNECT hasn't come yet. Each takes up to 15 KB.
pub const PLACES: usize = 10_000;
/// New handshakes a second for each core, unless HANDSHAKES says otherwise. A device takes 1.3 ms.
pub const EACH_CORE: usize = 300;
/// Seconds of work in the line. lean-c-iot-client gives up a handshake after 10.
const LINE: usize = 8;

/// One that isn't connected yet.
pub struct Newcomer {
    number: u64,
    from: IpAddr,
    turn: Notify,
    closed: Notify,
}

impl Newcomer {
    /// Until somebody else needs its place.
    pub async fn closed(&self) {
        self.closed.notified().await;
    }
}

struct Group {
    since: u64, // its place in the order of turns
    members: BTreeMap<u64, Arc<Newcomer>>,
}

/// Newcomers by their address.
#[derive(Default)]
struct Crowd {
    all: usize,
    last: u64,
    groups: HashMap<IpAddr, Group>,
    turns: BTreeMap<u64, IpAddr>,          // the address that has waited longest is first
    sizes: BTreeSet<(usize, i64, IpAddr)>, // the largest is last. Of the same size: see `rank`
    newest: bool,
}

impl Crowd {
    fn rank(&self, from: IpAddr) -> Option<(usize, i64, IpAddr)> {
        let members = &self.groups.get(&from)?.members;
        // Of addresses with the same number, the one goes last whose member would be closed.
        let rank = if self.newest { *members.last_key_value()?.0 as i64 } else { -(*members.first_key_value()?.0 as i64) };
        Some((members.len(), rank, from))
    }

    fn change<T>(&mut self, from: IpAddr, change: impl FnOnce(&mut BTreeMap<u64, Arc<Newcomer>>) -> T) -> T {
        if let Some(rank) = self.rank(from) {
            self.sizes.remove(&rank);
        }
        self.last += 1;
        let group = self.groups.entry(from).or_insert_with(|| {
            self.turns.insert(self.last, from);
            Group { since: self.last, members: BTreeMap::new() }
        });
        let before = group.members.len();
        let result = change(&mut group.members);
        self.all = self.all + group.members.len() - before;
        if group.members.is_empty() {
            self.turns.remove(&group.since);
            self.groups.remove(&from);
        }
        self.sizes.extend(self.rank(from));
        result
    }

    fn add(&mut self, n: &Arc<Newcomer>) {
        self.change(n.from, |members| members.insert(n.number, n.clone()));
    }

    fn remove(&mut self, n: &Newcomer) -> bool {
        self.groups.contains_key(&n.from) && self.change(n.from, |members| members.remove(&n.number)).is_some()
    }

    /// The oldest or the newest of the address that has the most.
    fn to_close(&self) -> Option<Arc<Newcomer>> {
        let members = &self.groups[&self.sizes.last()?.2].members;
        let one = if self.newest { members.last_key_value() } else { members.first_key_value() };
        one.map(|(_, n)| n.clone())
    }

    /// The oldest of the address whose turn it is, which then goes to the end.
    fn next(&mut self) -> Option<Arc<Newcomer>> {
        let (_, from) = self.turns.pop_first()?;
        self.last += 1;
        let group = self.groups.get_mut(&from)?;
        group.since = self.last;
        self.turns.insert(self.last, from);
        self.change(from, |members| members.pop_first()).map(|(_, n)| n)
    }
}

#[derive(Default)]
struct Lists {
    last: u64,
    unfinished: Crowd, // we wait for them, so the oldest is the least likely to be a device
    line: Crowd,       // they wait for us, and the oldest is next
    closed: usize,
    refused: usize,
}

impl Lists {
    fn close(&mut self, n: &Newcomer) {
        self.unfinished.remove(n);
        self.line.remove(n);
        n.closed.notify_one();
    }
}

pub struct Door {
    lists: Mutex<Lists>,
    places: usize,
    rate: usize, // handshakes a second. 0: no limit, and no line
    waiting: Notify,
}

impl Door {
    pub fn new(places: usize, rate: usize) -> Door {
        let line = Crowd { newest: true, ..Crowd::default() };
        Door { lists: Mutex::new(Lists { line, ..Lists::default() }), places, rate, waiting: Notify::new() }
    }

    fn lists(&self) -> MutexGuard<'_, Lists> {
        self.lists.lock().unwrap()
    }

    /// Unfinished now, closed for want of a place, refused because the line was full.
    pub fn counts(&self) -> [usize; 3] {
        let l = self.lists();
        [l.unfinished.all, l.closed, l.refused]
    }

    pub fn enter(&self, from: IpAddr) -> Arc<Newcomer> {
        let mut l = self.lists();
        l.last += 1;
        let n = Arc::new(Newcomer { number: l.last, from, turn: Notify::new(), closed: Notify::new() });
        l.unfinished.add(&n);
        if l.unfinished.all > self.places
            && let Some(one) = l.unfinished.to_close()
        {
            l.closed += 1;
            l.close(&one);
        }
        n
    }

    /// It is connected, or gone.
    pub fn leave(&self, n: &Newcomer) {
        let mut l = self.lists();
        l.unfinished.remove(n);
        l.line.remove(n);
    }

    /// Its first message is here. Waits until we have time for its handshake.
    pub async fn turn(&self, n: &Arc<Newcomer>) {
        if self.rate == 0 {
            return;
        }
        {
            let mut l = self.lists();
            l.line.add(n);
            if l.line.all > self.rate * LINE
                && let Some(one) = l.line.to_close()
            {
                l.refused += 1;
                l.close(&one);
            }
        }
        self.waiting.notify_one();
        n.turn.notified().await;
    }

    /// Gives the turns.
    pub async fn run(&self) {
        let mut pace = Pace::new(self.rate as u32);
        loop {
            pace.turn().await;
            let next = self.lists().line.next();
            match next {
                Some(n) => {
                    pace.taken();
                    n.turn.notify_one();
                }
                None => self.waiting.notified().await,
            }
        }
    }
}
