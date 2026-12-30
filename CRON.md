Cron example (runs every 2 hours):

Add the following to your crontab (edit via `crontab -e`). `python3` must be the one the requirements are installed for: with a virtual environment, write its full path, e.g. `/path/to/webcrawler/.venv/bin/python`. Cron does not know what you `export` in a shell: if you use `WPS_DB_PATH` or another variable, put it on the line too, before `python3`, or cron works with another, empty database. Put quotes around a webhook address: `WPS_WEBHOOK_URL='https://...'`. Cron ends a line at a `%`: write `\%` for one, in a webhook address say.

```
# Run watcher every 2 hours
0 */2 * * * cd /path/to/webcrawler && python3 -m src.main run --once >> "$HOME/website-watcher.log" 2>&1
```

Systemd timer is preferred for nicer integration. See `systemd/` folder for examples.

`sudo ./install_service.sh` installs that timer. The service then has its own settings (`/etc/default/website-watcher`) and its own database (`/var/lib/website-watcher/watcher.db`), so sites added with a plain `add-site` in the checkout are not in it. The script prints the command that adds one. For `--browser` its user needs a browser too: an installed Chrome, or `sudo runuser -u website-watcher -- env HOME=/var/lib/website-watcher /path/to/webcrawler/.venv/bin/playwright install chromium`.
