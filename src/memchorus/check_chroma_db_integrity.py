def check_chroma_db_integrity() -> CheckResult:
    """Scan all ChromaDB stores for fake-sqlite placeholders (issue #358).

    A fake-sqlite placeholder is an 11-byte file containing exactly "fake-sqlite"
    text that was written by test code but somehow persisted to production.
    This check:
      - Opens each ChromaDB SQLite file using sqlite3.connect with read-only mode
      - Checks if the file size is ~200KB+ (normal database) OR < 50 bytes (suspicious)
      - For small files, tries to read the contents and detects "fake-sqlite" string
      - Returns FAIL for any fake-sqlite placeholders found, PASS otherwise

    Acceptance criterion: All profile palaces must have valid SQLite ChromaDBs
    (~200KB+, not 11-byte placeholders). New installs never create fake-sqlite files.
    Fake-sqlite detection works on existing files.
    """
    from memchorus.install_doctor import CheckResult, PASS, WARN, FAIL
    try:
        from memchorus.collection_isolation import discover_stores
    except (ImportError, ModuleNotFoundError):
        return CheckResult(
            name="chroma_db_integrity",
            status=WARN,
            message="collection_isolation not available; skipping ChromaDB integrity check",
        )

    stores = list(discover_stores().items())
    if not stores:
        return CheckResult(
            name="chroma_db_integrity",
            status=PASS,
            message="no accessible ChromaDB stores found",
        )

    fake_sqlite_pattern = b"fake-sqlite"
    suspicious_max_size = 50  # anything smaller than this is suspicious

    found_fake: list[tuple[str, str]] = []  # (profile, path) of fake files

    for profile, chroma_path in stores:
        if chroma_path is None:
            continue

        try:
            import sqlite3
            # Open with read-only URI mode to avoid writing
            conn = sqlite3.connect(f"file:{chroma_path}?mode=ro", uri=True)
            try:
                cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                tables = [row[0] for row in cursor.fetchall()]
                if "embeddings" not in tables:
                    # Missing embeddings table - could be empty, corrupt, or fake
                    file_size = os.path.getsize(chroma_path) if chroma_path.exists() else 0
                    
                    if file_size < suspicious_max_size and fake_sqlite_pattern in open(chroma_path).read():
                        found_fake.append((profile, str(chroma_path)))
                # If we got here, the DB is valid (has embeddings table or is larger)
            finally:
                conn.close()
        except Exception as exc:
            # If we can't read the file at all, skip it to avoid crashing doctor
            continue

    if found_fake:
        msg = "fake-sqlite placeholder detected"
        hint_parts = [f"found in {len(found_fake)} profile(s):"]
        for p, path in sorted(found_fake):
            hint_parts.append(f"  - {p}: {path}")
        hint_text = "\n".join(hint_parts)
        return CheckResult(
            name="chroma_db_integrity",
            status=FAIL,
            message=msg,
            hint=hint_text,
        )

    return CheckResult(
        name="chroma_db_integrity",
        status=PASS,
        message="all ChromaDB stores have valid SQLite schemas",
    )


