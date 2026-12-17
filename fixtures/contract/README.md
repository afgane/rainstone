# Contract fixtures

Sanitized payloads shaped like the real source responses, used by the adapter
tests. Identifiers, project names and tool IDs are synthetic; the structures,
field nesting and event sequences follow observations captured from a CI
instance and the AnVIL dev instance. The Spot and flex-start GPU payloads are
built from Google's documented Batch and Compute API shapes, not captured
responses.

| File | Shape and scenario |
| --- | --- |
| `batch-job-retry.json` | A Batch job whose task events contain a provider retry on the same VM, including the `RETRIED` event and exit code 125 |
| `batch-job-galaxy-error.json` | A Batch resource reporting `SUCCEEDED` for a job Galaxy recorded as an error |
| `compute-instance.json` | A Compute instance description for that VM, with its provider-created Batch label |
| `batch-job-spot-t4.json` | A Spot Batch job on an N1 machine with a T4 GPU attached through the allocation policy |
| `compute-instance-spot-t4.json` | The Compute description of that Spot VM, listing its attached T4 |
| `batch-job-flex-start.json` | A flex-start Batch job on an A2 machine that waited about two hours for capacity |
| `compute-instance-flex-start.json` | The Compute description of that flex-start VM, listing the A100 its machine type comes with |
| `logging-entries.json` | Insert and delete operation markers that recover the VM lifecycle window after deletion |
| `kubernetes-pods.json` | Job pods on the baseline node and on an unmatched node, including a container restart and running work |
| `kubernetes-nodes.json` | Node descriptors with and without a provider ID |

No credentials, endpoints, command lines, logs or dataset contents appear here.
Live operational evidence stays outside this repository.
