# The one-shot `nats-init` service: the nats CLI plus this folder's stream definitions.
# Copied in, not bind-mounted, so it also works from a checkout Docker can't mount (a network
# share, a remote Docker host).
FROM natsio/nats-box:0.20.2
COPY bootstrap.sh /topology/bootstrap.sh
COPY streams/ /topology/streams/
ENTRYPOINT ["/bin/sh", "/topology/bootstrap.sh"]
