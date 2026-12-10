# Bundled components: Duplicate Sweep v1.0.1

Release candidate Windows executable SHA-256: `ab8f05a427778b2490fbf6fcbf8dfb73af7aa5fc3dd1ed332285d9d1ddf3fac5`

| Component | Version | Evidence |
| --- | --- | --- |
| CPython | 3.12.10 | Version resource in `python312.dll` |
| PyInstaller bootloader | 6.22.3 | Build log installed PyInstaller 6.22.3; the executable contains its embedded archive. |
| OpenSSL | 3.0.16 | `libcrypto-3.dll` and `libssl-3.dll` version resources |
| Microsoft VC runtime | 14.42.34438.0 | `VCRUNTIME140.dll` version resource |
| Windows Universal CRT | 10.0.26100.1742 | Version resource in `ucrtbase.dll`. |
| Microsoft VC runtime helper | 14.42.34438.0 | `VCRUNTIME140_1.dll` version resource |
| libffi | 3.4.4 | CPython Windows build manifest pins 3.4.4. Bundled DLL SHA-256 matches v1.0.0. No embedded version resource. |

This inventory is not a complete software bill of materials or a security guarantee. Verify against the binary for each new release.
