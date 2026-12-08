---
description: Run deterministic 4-check local + Cloud Run health verification (dynamic service, binary 0/1)
---

Run all 4 checks independently without `&&` short-circuiting and report combined exit code (`0` = all pass, `1` = any fail):

```bash
rc=0
svc=$(python3 -c 'import json, pathlib; p=pathlib.Path(".citc/active_session.json"); s=json.loads(p.read_text()).get("service","botmart") if p.exists() else "botmart"; print(s.split("/")[-1])')
git rev-parse --short HEAD || rc=1
bin/piper prr "$svc" || rc=1
bin/piper dirt "$svc" || rc=1
gcloud run services list --region=asia-south1 --project=gen-lang-client-0538492463 --format="table(metadata.name,status.url,status.conditions[0].status)" || rc=1
exit $rc
```
