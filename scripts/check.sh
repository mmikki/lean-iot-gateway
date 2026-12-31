#!/bin/bash
# Every check of this project, the same here and in GitHub (.github/workflows/check.yml). Needs Podman only.
#   scripts/check.sh           what a change must pass: lint unit component vulnerabilities
#   scripts/check.sh quick     lint unit, for every save
#   scripts/check.sh STEP...   lint unit component vulnerabilities real-client health firmware
# Each part's output is in build/check/PART.log. Never run two at once: they use the same names.
# FILES="tests/test_tls.py": only these files of the step component.
# real-client, health and firmware need lean-iot-cloud-demo beside this repository: they build their devices from its files.
# CLIENT=main: with another lean-c-iot-client than the pinned one: a branch, a tag or a whole commit. Every week: .github/workflows/weekly.yml.
set -uo pipefail
cd "$(dirname "$0")/.."
image=localhost/lean-iot-gateway
client=29cc7bd2e3b7ad89dcd141e5b7611a8cca66d9b36b21c408e321a16677f4b5c2   # lean-c-iot-client 0.11.0. docs/compatibility.md is for this one
if [ "${CLIENT:-}" ]; then     # always by its commit: an image made of an older `main` isn't taken for the new one
    [[ $CLIENT =~ ^[0-9a-f]{64}$ ]] && client=$CLIENT ||
        client=$(git ls-remote https://github.com/mmikki/lean-c-iot-client "refs/heads/$CLIENT" "refs/tags/$CLIENT" "refs/tags/$CLIENT^{}" | cut -f 1 | tail -n 1)
    [ "$client" ] || { echo "lean-c-iot-client has no $CLIENT"; exit 2; }
    echo "with lean-c-iot-client $CLIENT: $client"
fi
device=$image-device:${client:0:7}
postgres=docker.io/library/postgres:18.7-trixie@sha256:5bf055c7e002b432aea71501b03b09c53097f68e4456a87529efb48637fae579
trivy=docker.io/aquasec/trivy:0.77.0@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36
log=build/check; mkdir -p $log build/client

# The parts of the steps. Those of one step don't depend on each other.
lint-rust() {     # the two volumes make the second time quick
    podman run --rm -v lean-iot-gateway-lint:/target -v lean-iot-gateway-registry:/usr/local/cargo/registry -e CARGO_TARGET_DIR=/target $image:rust \
        sh -c 'cargo fmt --check && cargo clippy --locked -q --all-targets -- -D warnings'
}
lint-python() { podman run --rm -v "$PWD:/w:ro,z" -w /w $image:tests sh -c 'python -m ensurepip >/dev/null; python -m pip install -q --root-user-action=ignore ruff==0.17.8 2>/dev/null; ruff check --no-cache .'; }
lint-shell() { bash -n scripts/check.sh; }
unit() { podman run --rm --network none $image:rust /unit-tests; }
vulnerabilities-packages() { podman run --rm -v "$PWD:/w:ro,z" $trivy fs -q --scanners vuln,secret --skip-dirs build --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 /w; }
vulnerabilities-image() {
    podman save -q -o build/image.tar $image:tests && podman run --rm -v "$PWD/build/image.tar:/image.tar:ro,z" $trivy image -q --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 --input /image.tar
    local result=$?; rm -f build/image.tar; return $result
}

pod_up() {        # pod_up OPTIONS...: the pod $pod with a new database. It goes when this part ends.
    trap 'podman pod rm -f -t 1 "$pod"; podman volume rm -f "$pod"' EXIT
    podman pod rm -f -t 1 "$pod"
    podman pod create --name "$pod" "$@" && podman run -d --pod "$pod" --name "$pod-db" --shm-size 256m -e POSTGRES_HOST_AUTH_METHOD=trust \
        $postgres -c max_connections=200 || return 1
    # Over TCP: while it sets itself up, it answers on its Unix socket only.
    local n; for n in {1..150}; do podman exec "$pod-db" pg_isready -q -h 127.0.0.1 -U postgres && break; sleep 0.2; done
    # As in real life: the tables' owner makes them, and the nodes' user has fewer rights. Nobody else has one.
    in_pod --rm $image:tests lean-iot-gateway create-tables && podman exec "$pod-db" psql -qU postgres -v ON_ERROR_STOP=1 \
        -c 'CREATE ROLE node1 LOGIN IN ROLE lean_gateway'
}
in_pod() { podman run --pod "$pod" -e DB="host=127.0.0.1 user=postgres dbname=postgres" -e NODE_DB="host=127.0.0.1 user=node1 dbname=postgres" "$@"; }

component() {     # component FILE: one file of tests, with its own database
    pod=lean-iot-gateway-$1; pod_up || return 1
    mkdir -p build/journal; rm -f "build/journal/$1.db"*      # what tiny-test-harness saw, for a failure
    in_pod --rm -v "$PWD/build/journal:/journal:z" -e TTH_JOURNAL="/journal/$1.db" $image:tests python -m pytest -q -ra --durations=3 "tests/$1.py"
}
real-client() {   # real-client SCENARIO, of tests/real_client.py, or `milestone`, `will` or `forwarder`: tests/$1.py, or `held`, `trouble` or `flood`: tests/health.py
    local script="tests/real_client.py $1" own_nodes= image_of=linux port=8883
    case $1 in
    milestone | will) script=tests/$1.py own_nodes=yes ;;
    held | trouble | flood) script="tests/health.py $1" own_nodes=yes ;;
    forwarder) script=tests/forwarder.py image_of=forwarder ;;
    records) image_of=records ;;
    clean) port=443 ;;                                   # as where a firewall lets nothing else out
    esac
    pod=lean-iot-gateway-real-client-$1; podman volume rm -f $pod; podman volume create $pod
    # The demo's certificates have the serial number as their common name too. Here they differ, or the wrong one could pass.
    podman run --rm --network none -e DEMO_DEVICES=1 -v "$pod:/out" "$device-linux" sh -c 'cd /usr/local/lib/demo &&
        sed -i "s/COMMON_NAME, name)/COMMON_NAME, \"name of \" + name)/" factory.py && grep -q "name of" factory.py && python3 factory.py' || return 1
    local share=; [[ $1 != @(milestone|will) ]] || share=--share=net,ipc,uts,pid        # they stop the database's processes, and the device's
    pod_up --add-host emqx:127.0.0.1 $share || return 1       # the name in the server's certificate
    in_pod --rm -v "$pod:/keys" $image:tests python tests/tokens.py /keys/access || return 1
    [ $own_nodes ] ||             # or it starts them itself
    in_pod -d --name "$pod-gateway" -v "$pod:/keys:ro" -e DB="host=127.0.0.1 user=node1 dbname=postgres" -e INSECURE=yes \
        -e TOKENS=/keys/access/tokens -e NODE_TOKEN=/keys/access/node -e MAX_QOS=1 -e BUFFER_MB=$([ "$1" = full ] && echo 1 || echo 64) -e MQTT_PORT=$port -e TLS_CERT=/keys/emqx/broker.pem \
        -e TLS_KEY=/keys/emqx/broker.key -e TLS_CLIENT_CA=/keys/emqx/manufacturer-ca.pem $image:tests
    podman run -d --pod "$pod" --name "$pod-device" --user 0 -e SCENARIO="$1" -e CHANGE_EVERY_MS=$([ "$1" != flood ] || echo 60000) -v "$pod:/out" -v "$PWD/build/client:/client:ro,z" "$device-$image_of" \
        sh -c 'ln -s /out/devices /devices
            options() { sed -i "s|$1|$2|" /usr/local/lib/demo/run_devices.py; }
            options "\"--health\"," ""      # only the scenarios about it: a report is one more message to count
            case $SCENARIO in
            will) options "\"--model\"" "\"--will\", \"d2c/DEMO-0001/status\", \"--model\"" ;;
            clean) options "\"--session-expiry\", \"3600\"" "\"--clean\""
                options "\"8883\"" "\"443\", \"--profile\", \"aws\"" ;;      # the one that asks for a protocol by name there
            held) options "\"--model\"" "\"--health\", \"--keep-alive\", \"60\", \"--model\"" ;;
            trouble) options "\"--model\"" "\"--health\", \"--modem\", \"/tmp/modem\", \"--io-fail-every\", \"2\", \"--model\""
                python3 /client/modem_trouble.py & ;;
            flood) options "\"--model\"" "\"--health\", \"--model\"" ;;
            forwarder) options "\"iotc-ref\"" "\"iotc-forwarder\""      # without registering, its rules are in the file
                options "\"--register\", \"--reg-ack-timeout\", \"2000\"" "\"--publish-limit\", \"0,0\", \"--forwarder\", \"/client/forwarder.json\""
                options "\"--monitor-check\", os.environ.get(\"CHECK_S\", \"43200\"), " ""
                local-broker -c /client/mosquitto.conf & ;;
            esac
            python3 /usr/local/lib/demo/run_devices.py | tee /out/device.log'
    in_pod --rm -v "$pod:/keys:ro" -v "$PWD/build/client:/client:ro,z" $image:tests python $script; local result=$?
    echo "--- the device's log"; podman logs "$pod-device" 2>&1 | tail -n 60 | cut -c 1-300
    return $result
}

client-image() {  # client-image NAME: one of those that lean-iot-cloud-demo makes of the client
    podman build -q --target "$1" --build-arg "LEAN_REF=$client" -t "$device-$1" ../lean-iot-cloud-demo/device
}
client-images() { # its Linux application, two other builds of it, and its simulated modem and schemas
    local v
    rm -rf build/client; mkdir build/client
    client-image linux && client-image source &&
        podman run --rm "$device-source" tar -C /src -c tests/system/modem.py api/schemas | tar -x -C build/client --strip-components=2 &&
        cp tests/modem_trouble.py build/client/ &&
        for v in forwarder records; do
            podman build -q --build-arg "SOURCE=$device-source" --build-arg "LINUX=$device-linux" -t "$device-$v" -f "tests/$v.Containerfile" tests || return 1
        done || return 1
    printf 'listener 1884 127.0.0.1\nallow_anonymous true\n' > build/client/mosquitto.conf
    printf '%s\n' '{"v": 1, "local": {"broker": "127.0.0.1:1884", "session_expiry_s": 3600}, "memory": {"window": 16}, "fwd": {"rules": [' \
        '{"name": "telemetry", "dir": "up", "from": "sensors/+/data", "to": "telemetry/{2}"},' \
        '{"name": "commands", "dir": "down", "from": "cmd/#", "to": "actuators/{#}"}]}}' > build/client/forwarder.json
}
firmware-images() { client-image maker && client-image boards; }   # who builds and signs the reference firmware, and the emulated boards
firmware() {      # tests/firmware.py: a board, and two new versions of its software
    pod=lean-iot-gateway-firmware; podman volume rm -f $pod; podman volume create $pod
    podman run --rm --network none -e DEMO_DEVICES=0 -e DEMO_BOARDS=1 -v "$pod:/out" "$device-linux" sh -c 'cd /usr/local/lib/demo &&
        sed -i "s/COMMON_NAME, name)/COMMON_NAME, \"name of \" + name)/" factory.py && grep -q "name of" factory.py && python3 factory.py' &&
        podman run --rm --network none --user 0 -v "$pod:/out" --entrypoint sh "$device-maker" -c 'mkdir /out/firmware /out/releases && rmdir /firmware /releases &&
            ln -s /out/firmware /out/releases / && for v in "" "release 1.1.0" "release 1.2.0"; do python3 /usr/local/lib/demo/maker.py $v || exit 1; done' || return 1
    # The board asks the name server in its own container, and 10.0.2.2 is how QEMU calls the computer that it runs on.
    pod_up --add-host emqx.internal:10.0.2.2 --dns 127.0.0.1 || return 1
    in_pod --rm -v "$pod:/keys" $image:tests python tests/tokens.py /keys/access || return 1
    podman run -d --pod "$pod" --name "$pod-board" --user 0 -v "$pod:/out" "$device-boards" \
        sh -c 'ln -s /out/boards /out/firmware / && python3 /usr/local/lib/demo/run_boards.py | tee /out/device.log'
    in_pod --rm -v "$pod:/keys:ro" -e SERIAL=FW-0001 $image:tests python tests/firmware.py; local result=$?
    echo "--- the board's log"; podman logs "$pod-board" 2>&1 | tail -n 60 | cut -c 1-300
    return $result
}

build() {
    podman build -q --target rust -t $image:rust . >$log/build.log 2>&1 && podman build -q --target tests -t $image:tests . >>$log/build.log 2>&1 ||
        { tail -30 $log/build.log; echo "FAILED  build"; exit 1; }
}

running=(); failed=0
start() {         # start PART [ARGUMENT], in the background
    local name=$1; [ "$1" != component ] || name=$2; [ "$1" != real-client ] || name=$1-$2
    ( start=$SECONDS; if ( "$@" ) >"$log/$name.log" 2>&1; then echo "ok      $name ($((SECONDS - start)) s)"; else echo "FAILED  $name ($((SECONDS - start)) s): $log/$name.log"; exit 1; fi ) &
    running+=($!)
}
finish() { local p; for p in "${running[@]}"; do wait "$p" || failed=1; done; running=(); }

[ $# -gt 0 ] || set -- lint unit component vulnerabilities
[ "$*" != quick ] || set -- lint unit
for s; do case $s in lint | unit | component | vulnerabilities | real-client | health | firmware) ;; *) sed -n '2,9p' "$0"; exit 2 ;; esac; done
build
[[ ! " $* " =~ \ (real-client|health|firmware)\  ]] || { start client-images; finish; [ $failed = 0 ] || exit 1; }
[[ " $* " != *" firmware "* ]] || { start firmware-images; finish; [ $failed = 0 ] || exit 1; }
for s; do
    case $s in
    lint) start lint-rust; start lint-python; start lint-shell ;;       # beside the unit tests
    unit) start unit; finish ;;
    component) finish; for f in ${FILES:-tests/test_*.py}; do start component "$(basename "$f" .py)"; done; finish ;;
    vulnerabilities) start vulnerabilities-packages; start vulnerabilities-image; finish ;;
    real-client) start real-client limits; start real-client outage; start real-client milestone; start real-client clean; start real-client full; start real-client crazy; start real-client will; start real-client forwarder; start real-client records; finish ;;
    firmware) start firmware ;;                                         # beside those after it
    health) start real-client held; start real-client trouble; start real-client flood ;;      # held takes six minutes: before real-client, beside it
    esac
done
finish
[ $failed = 0 ] && echo "all passed" || { echo "something failed"; exit 1; }
