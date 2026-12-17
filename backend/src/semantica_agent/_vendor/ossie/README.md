# Apache Ossie validator

Unmodified Apache Ossie core schema, validator, loader and attribution files from
[commit f215e7758e62353d44f76c88f92343f33fbce4eb](https://github.com/apache/ossie/tree/f215e7758e62353d44f76c88f92343f33fbce4eb).
The relative layout is required by validation/validate.py. Update these files
together using git archive, verify the dependency pins against the validator
header, and rerun the export suite before changing the target revision.

S17.1 uses the following unmodified blobs at that revision (Ossie 0.3.0.dev0).

| File | SHA-256 |
| --- | --- |
| core-spec/ossie-schema.json | `32f10006a1ecfe6024ac152c3eeac31828f5d289d41153a4e1348db5bbd1b4f4` |
| ontology/ontology.json | `4e4732da74596b03a8ecc10f01fb98c612ce5c75c0e050619b16283c27689923` |
| ontology/mapping.json | `dfeb28d3be05d1bd0645dfdd42924155c17c3b5ab6ad10ae297e6e8c8f7909bd` |
| validation/validate.py | `a5f09199568035a0c2072ba8bc808eceb9e90bceff91f41fc7bad0df029fbd8c` |

Use `git show <revision>:<path>` in the upstream repository to obtain the bytes.
[Native admission](../../modules/semantics/native.py) verifies all three schemas
on first load and binds the upstream reference URLs in a local registry.
No document-supplied IRI is resolved. The upstream CLI alone skips some checks
for name-only references, so admission resolves names against the complete
candidate in memory. Change the revision, digests and fixtures together.
