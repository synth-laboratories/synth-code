# Engine SQLite journal

`SqliteStore::open` initializes the v2 journal in a file-backed SQLite database. Appends compare
the expected run cursor and commit consecutive facts in one immediate transaction. Reads page
forward from an exclusive cursor, with the same limits and ordering as the memory journal.

`tests/store_contract.rs` runs the shared contract against memory and SQLite and checks SQLite
reopen and rollback behavior.

```sh
cargo test --locked -p engine-store-sqlite --test store_contract
```
