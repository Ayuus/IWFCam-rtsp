#!/bin/bash
# Runs MediaMTX (RTSP server) and the bridge; exits if either stops, so the
# container's restart policy brings both back.
CONF=/etc/mediamtx.yml
if [ -n "$RTSP_USER" ]; then
  if [ -z "$RTSP_PASS" ]; then
    echo "error: RTSP_USER is set but RTSP_PASS is empty" >&2
    exit 2
  fi
  case "$RTSP_USER$RTSP_PASS" in
    *\'*)
      echo "error: RTSP_USER/RTSP_PASS may not contain a single quote" >&2
      exit 2;;
  esac
  U=$RTSP_USER
  P=$RTSP_PASS
  CONF=/tmp/mediamtx.yml
  cp /etc/mediamtx.yml "$CONF"
  cat >> "$CONF" <<EOT
authMethod: internal
authInternalUsers:
  # the bridge publishes from inside the container (localhost only)
  - user: any
    ips: ['127.0.0.1', '::1']
    permissions:
      - action: publish
  # everybody else needs the username/password to watch
  - user: '$U'
    pass: '$P'
    permissions:
      - action: read
EOT
  echo "RTSP authentication enabled for user '$RTSP_USER'"
fi
mediamtx "$CONF" &
MTX=$!
sleep 1
python -m iwfcam &
BRIDGE=$!
trap 'kill $MTX $BRIDGE 2>/dev/null' TERM INT
wait -n $MTX $BRIDGE
kill $MTX $BRIDGE 2>/dev/null
exit 1
