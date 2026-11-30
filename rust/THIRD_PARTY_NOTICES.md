# Native runtime redistribution

The Rust binding's `license = "Apache-2.0"` describes its own source code;
it does not relicense bundled third-party code. See [LICENSE](LICENSE).

Normal builds embed the complete verified native runtime archive in the user's
application or cdylib, including its `licenses/` directory. Runtime extraction
preserves those files. Distributors must retain the required licenses/notices
and provide them with their product as required by the applicable licenses;
embedding bytes or using a private extraction cache does not remove those
obligations. The source `.crate` contains no native binaries.

## Notice files in the pinned archives

Each archive contains the engine and bindings license bundles. Their inventories
are `licenses/THIRD_PARTY_COMPONENTS.md` and
`licenses/bindings/THIRD_PARTY_COMPONENTS.md`. Both layers ship `LICENSE`,
`NOTICE`, component license texts, `REDISTRIBUTION.md` and `MANIFEST.sha256`.
Follow the applicable redistribution instructions in the archive, including the
bindings instructions for the linked MariaDB Connector/C.

The source-package check verifies that the crate's [NOTICE](NOTICE) matches
the pinned engine's `licenses/NOTICE`. The crate also carries the
[historical zstd PATENTS text](PATENTS). Use the license and notice files in
the native archive when distributing its contents.

The manifest in `bundles/` selected by `[package.metadata.seekdb]` records
the SDK release, source commits, archive sizes and digests. Each SDK also
includes `BUILD-INFO.json` with its platform build provenance. [Cargo.toml](Cargo.toml)
