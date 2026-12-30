# The real client as a forwarder, beside the local broker of a Linux device: tests/forwarder.py. FROM the images that lean-iot-cloud-demo
# makes of the client. scripts/check.sh names them.
ARG SOURCE LINUX
FROM ${SOURCE} AS forwarder
RUN cd /src && cmake --preset fwd && cmake --build --preset fwd

FROM ${LINUX}
# A copy: the computer's own AppArmor profile, if it has one, confines /usr/sbin/mosquitto here too.
RUN apt-get update && apt-get install -y --no-install-recommends mosquitto && rm -rf /var/lib/apt/lists/* && \
    cp /usr/sbin/mosquitto /usr/local/bin/local-broker
COPY --from=forwarder /src/build/fwd/iotc-ref /usr/local/bin/iotc-forwarder
