# Forecast extractor: cuts places, members and radar out of NOAA's GRIB2 files (ecCodes, numpy)

# OpenCV (radar motion flow) as a wheel unpacked into /opt/cv: pip stays out of
# the runtime image, and --no-deps keeps Debian's numpy the only numpy
FROM debian:bookworm-slim AS cv
RUN apt-get update -qq && apt-get install -y -qq python3-pip >/dev/null \
    && pip3 install -q --no-deps --no-compile --break-system-packages --target /opt/cv opencv-python-headless==4.10.0.84

FROM debian:bookworm-slim
# dpkg-dev: Debian's python3-eccodes runs dpkg-architecture at import time
RUN apt-get update -qq && apt-get install -y -qq python3 python3-eccodes python3-numpy python3-h5py dpkg-dev ca-certificates >/dev/null \
    && apt-get clean
COPY --from=cv /opt/cv /opt/cv
ENV PYTHONPATH=/opt/cv
# Two malloc arenas: the pollers' threads each kept their own, the NEXRAD build's
# transients stranded ~500 MB in them
ENV MALLOC_ARENA_MAX=2
COPY extractor.py grib.py calibrate.py members.py rain.py storms.py sky.py stations.json storm_wind.json us_mask.npz seed.npz /app/
ENV PORT=3002
EXPOSE 3002
CMD ["python3", "/app/extractor.py"]
