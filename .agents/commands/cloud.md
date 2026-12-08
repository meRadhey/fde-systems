---
description: Run deterministic 4-check local + Cloud Run health verification (binary 0/1)
---

Run all 4 checks independently without `&&` short-circuiting and report combined exit code (`0` = all pass, `1` = any fail):

```bash
rc=0
git rev-parse --short HEAD || rc=1
bin/piper prr botmart || rc=1
bin/piper dirt botmart || rc=1
gcloud run services list --region=asia-south1 --project=gen-lang-client-0538492463 --format="table(metadata.name,status.url,status.conditions[0].status)" || rc=1
exit $rc
```
