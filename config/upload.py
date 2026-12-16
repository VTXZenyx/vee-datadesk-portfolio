from django.core.files.uploadhandler import MemoryFileUploadHandler, StopUpload


class BoundedUploadHandler(MemoryFileUploadHandler):
    """Reject excessive multipart bodies before writing uploads to disk."""
    # Session 17: catalogue workbooks up to 5 MiB (desk/onboarding.py IMPORT_BYTES) plus form overhead.
    limit = 6 * 1024 * 1024

    def handle_raw_input(self, input_data, META, content_length, boundary, encoding=None):
        self.activated = True
        self.received = 0

    def receive_data_chunk(self, raw_data, start):
        self.received += len(raw_data)
        if self.received > self.limit:
            raise StopUpload(connection_reset=False)
        return super().receive_data_chunk(raw_data, start)

