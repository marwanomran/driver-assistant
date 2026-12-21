"""Split engine package for the triage pipeline (02-engine §2.1:113-130).

The implementation lives in the modules below; `app/pipeline.py` stays the
public facade / monkeypatch surface and composes the mixins into `Pipeline`.

Import-direction rule: no module in this package imports `app.pipeline`,
`app.server` or `app.knowledge_agent` at module top. Facade-resolved seams
(`SlackReadOnlyClient`, `_ai_chat`, `_ai_decisions`) go through `seams.py`,
which does a lazy `import app.pipeline` inside each resolver function, so
patches applied on the facade keep intercepting engine call sites
(02-engine §2.3:170-187).
"""
