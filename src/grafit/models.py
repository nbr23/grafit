from dataclasses import dataclass, field


@dataclass
class ImportResult:
    file_path: str
    file_hash: str
    file_id: str = ""
    import_id: int | None = None
    status: str = "success"
    message_count: int = 0
    unknown_message_count: int = 0
    tables_affected: list[str] = field(default_factory=list)
    error_message: str | None = None

    @property
    def skipped(self):
        return self.status == "skipped"

    @property
    def failed(self):
        return self.status == "error"


@dataclass
class BatchImportResult:
    files_processed: int = 0
    files_imported: int = 0
    files_partial: int = 0
    files_skipped: int = 0
    files_outdated: int = 0
    files_excluded: int = 0
    files_failed: int = 0
    total_messages: int = 0
    total_unknown_messages: int = 0
    results: list[ImportResult] = field(default_factory=list)

    def add(self, result: ImportResult):
        self.results.append(result)
        self.files_processed += 1
        if result.status in ("success", "partial"):
            self.files_imported += 1
            self.files_partial += result.status == "partial"
            self.total_messages += result.message_count
            self.total_unknown_messages += result.unknown_message_count
        elif result.status == "skipped":
            self.files_skipped += 1
        elif result.status == "outdated":
            self.files_outdated += 1
        elif result.status == "excluded":
            self.files_excluded += 1
        else:
            self.files_failed += 1
