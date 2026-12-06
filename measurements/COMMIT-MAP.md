# Commit map

On 2026-12-06 the history of this repository was rewritten to remove personal data: one line of `SPEC.md` (section 12, the case 8 decision) named the person who delegated that decision, and now says "the project owner". That line entered in commit `ac8f25a`, so every commit from there on got a new SHA. The tree of each rewritten commit is the same as before except for that line. Authors, dates and messages did not change. Commit `b10e6be` (the specification and the sealed datasets) and everything before `ac8f25a` kept their SHAs, so the seal did not change.

The commit that had removed the name afterwards (`8df7effd718109b6891f39470312ff2723de1d1e`, "SPEC 12: no personal name in the case 8 decision") was left empty by the rewrite and was dropped.

The files under `measurements/` are records of past runs and were not edited, so the commits they name are the old ones. Use this table to find the rewritten commit that stands for each one.

## SHAs cited in measurements/

| Cited in | Old SHA | New SHA |
|---|---|---|
| `measurements/2026-12-05_dev_mock_mock-2-49-9-phones/` (`run.json`, `report.md`) | `873adf3b932e417659dcaaba761ede72aa5a3e96` | `10b106a57bcaf7035c00ffb88b9ab6e753624686` |
| `measurements/2026-12-05_dev_mock_mock-auth/` (`run.json`, `report.md`) | `3e514021f7931b037101e653ab3ed5116e316cd8` | unchanged (before `ac8f25a`) |

## Every rewritten commit, oldest first

| Old SHA | New SHA | Subject |
|---|---|---|
| `ac8f25a669856e30ba1b59b861a7061cb563a3f3` | `e8e1f06e9f8755af9d1091d29d33ee2a68c038df` | Case 8: a persistent 529 is expected to end as MODEL_TIMEOUT |
| `613d236d8db44c246c854af836779bd1be704528` | `f2a3012139fb3a7afce7c221c2807ed89aaafb7f` | Dev run on 2.49.9 with the case 8 decision: all gates pass |
| `16fe50f07ee0843df01d71a90edac94c8002185f` | `1d6ac6efa402e3fa8ae3dd92e070d4d33108e7df` | arrancar.ps1 refuses the home folder as -DataDir |
| `e40305a0eb12fc874bc56fd478f1078c374aca7a` | `636f88fdd32af6f850daec48f6436b8c5baea989` | check_leaks finds non-empty pinData in one-line exports too |
| `4ca1ee52bd22fc08c34b3796cd942d4b4b10a3eb` | `d986ca06af289a5e662efd7b53175d2c073f1977` | MX_PHONE leaves a date followed by an hour alone |
| `5d061a6f26f869b067eabe1cf9dd5de0eaaa8430` | `ce85d637d59540a84473d8c602187a69ef527f70` | README: the execution history also stores the webhook token |
| `6e6780710e7436a0fb157d3715d5ff9b6cfca2a0` | `2138ed29a79590aed3d0277984a512b438a910b8` | A probe keeps the 502 MODEL_UNAVAILABLE branch tested |
| `f574fa1054d6eff4f3ff705f56729a62a95249f8` | `e9c4b41fc078a4476ac1db14f169bd9a04522145` | Dev run on 2.49.9 after the code review fixes |
| `db9712ba9afa5291ee4c4a36f195c59792e1a28e` | `f1657e963a4e6ae34c8a6913423e660fb60f12be` | README: sweeper timing from the current run (88 s) |
| `873adf3b932e417659dcaaba761ede72aa5a3e96` | `10b106a57bcaf7035c00ffb88b9ab6e753624686` | MX_PHONE masks old national prefixes and numbers joined by a separator |
| `6522f7cf4880ddde062e4305eabcd8d27a8c43e8` | `5d31e538d827a77d5bd0737b9a57e822297eb5aa` | Dev run on 2.49.9 with the phone masking fix |
| `977760aa0f552740c48fe7130aa5c44488d8540f` | `86197a85508ea77cf8e4c8661dc655cd9acb0642` | Logging proxy for live runs (SPEC 11.2) |
| `542584de246de93fa38185d6b89b99709a772e5f` | `21e90c407d1e164de4cbfcb353c69853dcd7029d` | live_credential.py imports the real Anthropic key through a temp file |
| `0da6c09bf1b8e89972abe2d0871bae889c522efa` | `a506385c233e8672719b565a588f272d3e8eb454` | arrancar.ps1 keeps ANTHROPIC_API_KEY out of the n8n process |
| `2b3c556f549a4c31330b49ae898c9de1b21984b5` | `988e92aa0c0f7db4bef282736c173ba95fcef7ed` | Live mode in eval/run.py (SPEC 11.2, 11.3, 11.5) |
| `e5c0f7e5314436b92d67c49670fb5a793eb0da05` | `e1fdcec1b36fac7f50864f7a48479290510988f1` | Docs: live runs, the key's path into n8n and the spending limit |
| `750a79bdab2006a3460824877561cd4ee66d4bb1` | `9d22a55e3adc9120648fdfdf7d23b41baa1eea90` | The spending limit fails closed when an answer cannot be priced |
| `a7677f7825400719d0c7c45538c00e065baa951c` | `19ef5adc71c2958764001fb06c112ede655ea0c3` | A holdout run marks its folder before the first case |
| `632c7e65cc806cf85cc9493c89cb4e4e98af7659` | `759467640c79a626dcd63161a17990575a1963ed` | live_credential.py does not open n8n's encryption key file |
| `22f5c162bfc3f7002009ed89c0047178cfe06628` | `05b1ac7d488ee9672ebd7b96feba773f2c11fc84` | The API key is set only for the import, never at user level |
| `da645ffa9bae4ed92cbbe47de20cfeba69ce63d0` | `b4b76fd809917a73eec3ce54e409516497549712` | --max-usd must be a finite number above 0 |
| `19ec2a75ce587d1e95b49a45ef4360a66daed61c` | `b7bd47c42e379f8cf4fce2cac70d2e48b0f231e0` | Local URLs are checked with urlparse, not by prefix |
| `25d5451286b7f504e4947b75d9d3b8de2ffe77af` | `121cca9881f29587f9ca76d0e0d60a272cbcfa1c` | live_credential.py reports a temp file it cannot delete, and retries |
| `04fd610dc7291a17218084b0c3a0c5f2cc865dd5` | `cdec0ff45a7865eddb0cdc2b0f418fc673535472` | git_commit() checks git's exit code; a failure is never "clean" |
| `a0f4dc9f0ab64730b495ae06d4c5723fa085dd91` | `0ebd175e8d7a0fb88767368b71412cbf73e321a8` | The proxy never shares its port; run() live is tested end to end |
| `5db40fec829bcc8d2fe19f11b5b354d253abae37` | `9ff2a2f394eb092b427b62891a8ab87ed6840e0b` | Prices for claude-haiku-5-5 and claude-sonnet-5-5 |
| `a24fb28dfcbfa0958d388ab2d0a3a9c7164595f2` | `1b09828d181ee6a5ea799cfe7475aa09521c659a` | Workflow model: claude-haiku-5-5 |
| `0d4e8c3ef4251b1c66085672b02f9b5f2dfa544d` | `af16910e89014b8d577e3a702b25612ea664dd24` | SPEC 11.5: which commit each holdout run is made at |
| `a5e7e1739dc9578293131886f1c1e188db2ce665` | `01957738341bd84f6e7d523cd361e4e0a494a016` | SO_REUSEADDR is turned off on Windows only |
| `8d45bd0761d198b72ed87af066bb7e55884c9794` | `6bd69199b3a5d5a47dd5e2e11eaa053da90dc34d` | The harness does not need the key variable; leftovers go first |
