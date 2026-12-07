FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir .
# production needs LAN reachability: run the container with network_mode: host
# (default command runs the probe CLI; override CMD to run 'elgawa serve')
CMD ["elgawa", "watch", "--duration", "0"]
