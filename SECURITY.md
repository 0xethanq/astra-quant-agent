# Security Policy

## Supported Versions

Security fixes are backported to the latest GA release across all three AstraQuant editions (`okx`, `gate`, `binance`).

| Version | Supported |
| :--- | :--- |
| `1.0.8+` | Yes |
| `< 1.0.8` | No (upgrade immediately) |

## Reporting a Vulnerability

Please **do not** open public GitHub issues for suspected security vulnerabilities.

Instead, report vulnerabilities privately via one of the following channels:

1. **GitHub Security Advisories** (preferred): Open a private advisory in the repository's **Security -> Advisories** tab.
2. **Private email**: Contact the maintainer at the commit email address for this repository with:
   - Affected edition(s) and commit/version
   - Clear reproduction steps or a minimal proof of concept
   - Expected vs. actual impact

We aim to acknowledge reports promptly, validate impact, and ship coordinated fixes across all supported editions (`okx`, `gate`, and `binance`).

### Strategy package signatures

To pin a publisher for a specific package, create `strategy_trusted_keys.json` in the configured data directory. Use a JSON object mapping each exact lowercase package ID to its independently verified 32-byte Ed25519 public key in lowercase hex. Keep write access restricted to the operator. The application never imports keys from a package.

Publishers sign the bytes returned by `astra_backend.strategy_hub.schema.signature_message(AstraPackage.model_validate(package))` offline. Put the lowercase hex signature in `integrity.ed25519`. This signs all normalized fields including evidence, excluding the integrity envelope. Use the same schema version for signing and verification.

Pinned IDs require a valid signature. Other unsigned packages remain available for review with an unverified origin. A signature with no corresponding local key blocks import. Check the exact ID before importing, since a renamed copy is a different package. A digest alone does not authenticate the publisher.
