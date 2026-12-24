# Web apps

An app that listens on a port needs some preparation, because several copies of it will run on one computer: one for each lane, and one
for the test of the queue.

## 1. Give every copy its own port

```toml
# lanecrew.toml
[ports]
names = ["PORT", "TEST_PORT"]
```

Every lane now has numbers of its own in these environment variables, until it has landed: `PORT=20000` and `TEST_PORT=20001` in one lane,
`PORT=20010` and `TEST_PORT=20011` in the next. Take the names that your app reads already, one for each server that it starts.

All commands that `lane` runs for a lane get them: `lane setup`, `lane gate`, `lane run`, `lane serve`, and the tests of its tester. The
queue has numbers too when it tests on your computer. In your own terminal and on GitHub they are not set, so always give a default.

| Your app | What to do |
|---|---|
| Next.js | Nothing: `next dev` and `next start` [read `PORT`](https://nextjs.org/docs/app/api-reference/cli/next). |
| Vite | `server: { port: Number(process.env.PORT ?? 5173), strictPort: true }` in `vite.config.js`, and the same for `preview`. Without [`strictPort`](https://vite.dev/config/server-options#server-strictport), Vite takes another number when this one is in use, and nobody notices. |
| A server in Node | `app.listen(Number(process.env.PORT ?? 3000))` |
| Docker Compose | `ports: ["${DB_PORT:-5432}:5432"]`. The containers do not collide, because [Compose names them after the folder](https://docs.docker.com/compose/how-tos/project-name/), and every lane has its own. A `name:` in the file would undo that. |
| It takes the number only as an argument | The session writes its own number into the command, for example `lane serve -- python manage.py runserver 20010`. `$PORT` does not work there: the shell fills it in before `lane` has set it. |

Do you run batches in two projects at the same time? Then let the second one count from somewhere else: `first = 30000`.

## 2. Let browser tests open the right app

Give them a port of their own, so that they can run while somebody looks at the app. With Vite and Playwright:

```js
// playwright.config.js
import { defineConfig } from "@playwright/test";

const port = process.env.TEST_PORT ?? "5273";

export default defineConfig({
  use: { baseURL: `http://localhost:${port}` },
  webServer: {
    command: "npm run build && npm run preview",
    env: { PORT: port },
    url: `http://localhost:${port}`,
    reuseExistingServer: false,
  },
});
```

`reuseExistingServer: false` matters. The usual setting [takes whatever answers at that address](https://playwright.dev/docs/test-webserver).
That may be the app of another lane, and then the tests pass without having seen the change.

Browser tests belong in the gate, because nothing else decides what lands:

```toml
[project]
setup = "npm ci"

[gate]
command = "npm run lint && npm test"
```

The browsers themselves are installed once. All worktrees [share them](https://playwright.dev/docs/browsers#managing-browser-binaries).

## 3. Look at the app of a lane

The session that works on a lane starts its app in the background:

```sh
lane serve -- npm run dev
```

The app runs until the session lets go of the lane: because it is handed in, paused, or given to another session. Then it ends by itself.
For a page and an API that are two commands, the session starts two of these.

`lane show <lane>` says which numbers a lane has and which of them are in use, so you can open `http://localhost:20010` and look. If
nothing runs there, start it yourself: `lane serve --lane <lane> -- npm run dev`.

## 4. Data and secrets

- **A database in a file,** such as SQLite, needs nothing: every worktree has its own.
- **On a database server,** give every lane a database of its own. The port number makes a good name, because no two lanes have the same:
  `shop_20010`. When a lane has landed, a later one gets its numbers, so let the setup or the tests create the database from nothing.
- **Migrations** of two lanes get in each other's way. Let both lanes own `db:migrations` in [the plan](configuration.md#the-plan-plantoml),
  and one waits for the other. Do the same with the lock file when both add packages.
- **`.env`** is missing in a worktree, because Git ignores it.
  [Let `project.setup` copy it](troubleshooting.md#the-gate-behaves-differently-in-a-worktree). It should hold keys for development only: the
  sessions can read them.

## 5. Plan it

- **What all pages share comes first:** the layout, the colours, the types of the API. Give that to a lane of its own, and put a
  `checkpoint` in front of the lanes that build on it. Then you can look at it before three others repeat what you would change.
- **Ask for screenshots** in the acceptance criteria. The pull request then shows what people will see.

## 6. Before you connect it to a host

> **Does your host put the main branch online? Then everything that lands is live at once, and nobody has looked at it.** The queue lands
> what passes your tests. If you want to look first, use [`mode = "manual"`](merge-queue.md#mode--manual-people-merge), or let the host
> publish from another branch. lanecrew itself never deploys anything.

With `mode = "github"`, the queue pushes branches named `queue/…`. They only exist for the tests, but some hosts build every branch:

| Host | What to do |
|---|---|
| Vercel | [In `vercel.json`](https://vercel.com/docs/project-configuration/git-configuration): `{"git": {"deploymentEnabled": {"queue/*": false}}}` |
| Cloudflare Pages | Exclude `queue/*` under Settings > Build > [Branch control](https://developers.cloudflare.com/pages/configuration/branch-build-controls/). |
| Netlify | Nothing, unless you have switched on [branch deploys](https://docs.netlify.com/deploy/deploy-types/branch-deploys/) for all branches. |
