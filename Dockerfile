FROM python:3.12-slim-bullseye

ARG container_user=openg2p
ARG container_user_uid=1001
ARG container_user_gid=1001

RUN groupadd -g ${container_user_gid} ${container_user} \
 && useradd -m -u ${container_user_uid} -g ${container_user} ${container_user}

WORKDIR /app
RUN chown -R ${container_user}:${container_user} /app

COPY requirements.txt .
RUN pip install --upgrade pip \
 && pip install --no-cache-dir -r requirements.txt

COPY . .
RUN chmod +x entrypoint.sh

USER ${container_user}

# ROLE = worker | beat | cli
ENV ROLE=worker
ENTRYPOINT ["./entrypoint.sh"]
