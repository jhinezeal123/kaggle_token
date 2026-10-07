# Browser login and cookie recovery

web_session.py owns browser login, cookie extraction and registry updates.
recovery.py handles expired/revoked cookies and reads credentials from
D:\Documents\kaggle_token\profiles\credentials.json on each recovery.

Existing get_web_session/login_account tools and the account UI delegate here.
Recovery can refresh the browser session or log in with the configured
username/password. Additional Kaggle verification requires manual browser login;
invalid passwords do not cause continual retries.

The root web_session.py path remains a compatibility CLI entrypoint.