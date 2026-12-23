# Getting this onto GitHub

This folder is already a git repository: one commit on `main`, tagged `v1.1.1`, authored as gmwestrup.
You do not need to run `git init`.

## With GitHub Desktop
1. **File > Add local repository**, choose this folder.
2. **Publish repository**. Name it `stackroom`. Untick "Keep this code private" if you want it public.
3. **Repository > Push** so the tag goes too.

## With the command line
Create an empty repository called `stackroom` on GitHub (no README, licence or .gitignore), then:
```bash
cd stackroom
git remote add origin https://github.com/gmwestrup/stackroom.git
git push -u origin main --tags
```

## If the .git folder didn't survive unzipping
Some unzip tools skip hidden folders. Use the bundle instead:
```bash
git clone -b main stackroom.bundle stackroom
cd stackroom
git remote set-url origin https://github.com/gmwestrup/stackroom.git
git push -u origin main --tags
```

## After the first push
- The **Actions** tab runs the tests on Linux, starts Stackroom on Windows, and builds the Docker image. The
  image is published to `ghcr.io/gmwestrup/stackroom` only if it starts and answers.
- To pull the image without a login (Portainer, for example): your GitHub profile > **Packages** >
  `stackroom` > **Package settings** > **Change visibility** > Public.
- Later changes: `git add -A`, `git commit -m "..."`, `git push`. For a release, change `VERSION` in
  `app/web.py`, then `git tag -a v1.2.0 -m "Version 1.2.0"` and `git push --tags`.

`.gitignore` leaves out the `config` folder and database files, where your library details and tokens live.
