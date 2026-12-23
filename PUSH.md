# Putting a new version on GitHub

1. Unzip the package and copy everything inside its `stackroom` folder over your own `stackroom` folder. Choose
   to replace files. Your history and settings are kept, because the package has no `.git` folder.
2. In GitHub Desktop, the changed files appear. Type a summary such as `Stackroom 1.2.0` and press **Commit to main**.
3. Press **Push origin**.
4. On GitHub, the **Actions** tab runs the tests and builds the Docker image. When "Build Docker image" has a green
   tick, update Portainer: open the stack, then **Editor**, turn on **Re-pull image**, and press **Update the stack**.

To give the version its own Docker tag as well, go to **History** in GitHub Desktop, right-click the commit, choose
**Create tag**, type `v1.2.0`, and push again.

The `.bundle` file next to the folder is a spare copy with the full history. You only need it if your own copy is lost:
`git clone -b main stackroom-1.2.0.bundle stackroom`.
