# Server settings for Render (gunicorn reads this file automatically).
import os

bind = f"0.0.0.0:{os.environ.get('PORT', '10000')}"
workers = 1      # one worker so the rate limit and cache are shared
threads = 8      # handle several visitors at once
timeout = 120    # big videos can take a while to stream
