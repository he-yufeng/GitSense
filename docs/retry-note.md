# Adding retry logic

Suggested improvement: add exponential backoff when the spam API returns a rate-limit error. This makes the client more robust for batch processing.
