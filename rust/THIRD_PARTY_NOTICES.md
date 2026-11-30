# Native runtime redistribution

The Rust binding's `license = "Apache-2.0"` describes its own source code;
it does not relicense bundled third-party code. See [LICENSE](LICENSE).

Normal builds embed the complete verified native runtime archive in the user's
application or cdylib, including its `licenses/` directory. Runtime extraction
preserves those files. Distributors must retain the required licenses/notices
and provide them with their product as required by the applicable licenses;
embedding bytes or using a private extraction cache does not remove those
obligations. The source `.crate` contains no native binaries.

## Notice files in the pinned 1.4.1 archives

Each archive contains the engine and bindings license bundles. Their inventories
are `licenses/THIRD_PARTY_COMPONENTS.md` and
`licenses/bindings/THIRD_PARTY_COMPONENTS.md`. Both layers ship `LICENSE`,
`NOTICE`, component license texts, `REDISTRIBUTION.md` and `MANIFEST.sha256`.
Follow the applicable redistribution instructions in the archive, including the
bindings instructions for the linked MariaDB Connector/C.

The engine `licenses/NOTICE` is byte-identical in the four pinned SDK archives.
Its SHA-256 is `69b514d8f2db8c81495f6faad52918c55efedf9c94703c945a92859402fe1e70`.
The crate includes an exact copy in [NOTICE](NOTICE). The crate also carries the
[historical zstd PATENTS text](PATENTS) shipped with 1.4.0. Use the license and
notice files in the current native archive when distributing its contents.

The pinned manifest records the release, engine and bindings source commits,
and the verified file sizes and digests. Each SDK includes its platform build
provenance in `BUILD-INFO.json`. See the [native manifest](bundles/manifest-1.4.1.json).
