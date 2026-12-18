# web-diff-monitor
I built this lightweight webpage change monitor in Python to track real content updates without heavy browser automation or duplicate alert spam. It fetches target pages with httpx, strips noisy HTML and reduced to clean text, saves SHA-256 hashed snapshots in SQLite, generates readable unified diff on changes, and sends console or webhook alerts.
