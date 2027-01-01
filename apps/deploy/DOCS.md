# Deploy

This app deploys the configuration from `master` on GitHub, like running `git pull` and restarting Home Assistant over SSH. If something goes wrong, it goes back to the previous version. It runs once and stops, so it's normal that it isn't running.

## Installation

The configuration has to be a git checkout of this repository that is unlocked with git-crypt and has `master` checked out.

1. Under **Settings > Apps > Install app**, open the menu, select **Repositories** and add exactly this URL. The ID of the app depends on it.

   ```text
   https://github.com/joshuaspence/home-assistant-config
   ```

2. Install **Deploy**. Home Assistant builds it on the device, which takes a few minutes.

There is nothing to configure.

## What it does

1. It reads from `sensor.configuration_tested_commit` which commit to deploy. Home Assistant only offers commits that passed the tests.
2. It changes the files and checks the configuration.
3. It applies the changes:
   - It **reloads** automations, scenes and scripts if only these or their blueprints changed. The same goes for packages if only these parts of them changed: `automation`, `command_line`, `input_boolean`, `rest_command`, `scene`, `script` and `template`.
   - It does **nothing** for dashboards, ESPHome, Zigbee2MQTT and Frigate. Reload the page to see changes to a dashboard.
   - It **restarts** Home Assistant for everything else. The log shows which files and which parts of a package made that necessary.
4. It sends a notification with the result and with what's left to do by hand, such as the ESPHome devices to flash.

It goes back to the previous files if the configuration isn't valid, if a reload fails, or if Home Assistant isn't running normally within 10 minutes after a restart. In the last case, it also restarts Home Assistant once more.

## When it stops without changing anything

- **The alarm is arming, pending or triggered.** Try again afterwards.
- **A file that would change was also edited locally.** Either commit your edits, or select **Set aside and deploy** in the notification. That moves them to a branch such as `local/2027-01-31-093000` in the checkout. Edits to other files are kept and never get in the way.
- **There are local commits that aren't on `master`.** Open a pull request for them.
- **It would delete files that are listed in `.gitignore`.** This happens when a commit stops tracking files that are still in use. Pull it by hand:

  ```bash
  git rm --cached <files>
  ```

  ```bash
  git pull --no-rebase --ff-only
  ```

## Access

The app can change the files of the configuration, restart Home Assistant and use its API as an administrator. It doesn't need a login for GitHub, because the repository is public. The key for the secrets is already in the checkout.

## Changing this app

Raise `version` in `config.yaml` with every change, or Home Assistant won't offer the update. Updates aren't installed by a deploy, but under **Settings > Updates**.

Home Assistant treats every folder in this repository with a `config.yaml` as an app, so don't use that name for other files.

If a `.gitattributes` file starts to use another filter, the app needs its program and its settings too. They belong in `Dockerfile` and in `Repository.git()` in `deploy.py`.

To run the tests in the image of the app:

```bash
docker build --tag deploy apps/deploy
```

```bash
docker run --rm --volume "$PWD/apps/deploy/tests:/tests:ro" --env DEPLOY_PATH=/ deploy python3 -m unittest discover --start-directory /tests
```
