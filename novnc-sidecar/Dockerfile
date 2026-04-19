FROM alpine:3.20

RUN apk add --no-cache bash novnc websockify

# web root is /usr/share/novnc
EXPOSE 8080

ENV VNC_HOST=tracy
ENV VNC_PORT=5900
ENV NOVNC_PORT=8080

CMD sh -c '\
  echo "Starting noVNC -> ${VNC_HOST}:${VNC_PORT} on :${NOVNC_PORT}"; \
  websockify --web=/usr/share/novnc --heartbeat=30 0.0.0.0:${NOVNC_PORT} ${VNC_HOST}:${VNC_PORT} \
'
