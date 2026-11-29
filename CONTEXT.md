# Core terminology

**Build**:
The compiled outputs for a benchmark and its build configuration.

**Golden**:
The result of a fault-free execution used to classify an injected execution.

**Checkpoint**:
Saved simulator state from which a campaign can resume execution.

**Input Record**:
The fingerprints and settings used to identify the inputs to a Build, Golden or Checkpoint.

**Included File**:
A YAML file under `campaigns/` referenced by an `include:` path relative to the including file. The campaign supplies its own settings first. Included files supply missing settings in list order.

**Server Entry**:
A member's local settings for reaching a particular HFIM server and obtaining its credentials.

**Snapshot**:
The campaign inputs sent to a server for a submission, identified by their contents.

The [suite glossary](docs/reference/glossary.md) defines the terms used by the command and configuration reference.
