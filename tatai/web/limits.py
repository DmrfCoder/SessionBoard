"""Length limits of what the page may send: a prompt as typed, a prompt with a quoted message, and the
JSON body that carries either."""

MAX_PROMPT_CHARS = 20000      # one follow-up or new task, as typed
MAX_QUESTION_CHARS = 34000    # follow-up plus a quoted message
MAX_PROMPT_BODY = 256 * 1024  # 20000 CJK characters are about 60 KB of JSON, plus a quote

MAX_WORKFLOW_PROMPT_CHARS = 50000  # machine-submitted instructions, below native delivery limits
