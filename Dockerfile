# Local AI Cloud Compute Gateway for umbrelOS: local AI first, paid cloud models only when needed.

FROM python:3.12-alpine AS app
COPY server /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

FROM app AS test
COPY tests /app/tests
RUN python3 -m unittest discover -s tests && touch /tests-passed

FROM app
# makes the build run the tests
COPY --from=test /tests-passed /tests-passed
USER 1000:1000
EXPOSE 3000 3001
VOLUME /data

CMD ["python3", "server.py"]
