# The real client with a small buffer for what it gets (TLS-9), for the scenario `records` of tests/real_client.py. FROM the images that
# lean-iot-cloud-demo makes of the client. scripts/check.sh names them.
ARG SOURCE LINUX
FROM ${SOURCE} AS small
# CMake only warns of an option that it doesn't know: BOOL means that the client still has it.
RUN cd /src && cmake --preset release -B build/small -DIOTC_TLS_SMALL_RECORDS=ON && grep -qx IOTC_TLS_SMALL_RECORDS:BOOL=ON build/small/CMakeCache.txt && \
    cmake --build build/small --target iotc-ref

FROM ${LINUX}
COPY --from=small /src/build/small/iotc-ref /usr/local/bin/iotc-ref
