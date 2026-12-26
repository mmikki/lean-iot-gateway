//! What a device may do before the back end has released it: register, and take its configuration, its
//! maintenance and its firmware. The same as in lean-c-iot-client's cloud guide, section 2.

/// Below d2c/{serial}/.
pub fn may_send(topic: &str) -> bool {
    topic == "register" || topic == "fw/get" || topic.starts_with("cfg/")
}

/// Below c2d/{serial}/.
pub fn may_receive(topic: &str) -> bool {
    topic == "register/ack" || topic == "maint" || topic.starts_with("cfg/") || topic.starts_with("fw/")
}
