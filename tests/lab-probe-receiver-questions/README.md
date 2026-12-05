Synthetic fixtures for `scripts/lab-probe-receiver-questions.sh --dry-run`.

They are HAND-WRITTEN, not captured from a vendor. They prove the script's
parsing logic can say PASS, FAIL and VOID. They say nothing about what a real
Ironic sends. `node-get-planted.json` carries a planted `nodecidr` key (the
shape a peer fleet found: a vendor spelling that differs from the declared
name) and omits the declared key `owner`.
