# The Shiva Bowl site: setup

## 1. Make the repo
Create a new **public** GitHub repo (for example `shivabowl`) and upload these files at these exact paths:

- `index.html`, `og.png`, `icon.png`, `SETUP.md`
- `scripts/shiva.py`
- `.github/workflows/update.yml`, `.github/workflows/connect-yahoo.yml`, `.github/workflows/live.yml`
- `data/people.json`, `data/posts.json`, `data/rules.json`
- `photos/photos.tar.enc`

On a phone, create each folder first: Add file → Create new file, type a path like `scripts/readme.txt`, commit, then open the folder and upload into it.

Then go to Settings → Pages, set "Deploy from a branch", choose `main` and `/ (root)`.

## 2. Make a Yahoo developer app (one time)
1. Go to https://developer.yahoo.com/apps/create/ and sign in with your Yahoo account that's in the league.
2. Application name: anything (for example "Shiva Bowl site").
3. Redirect URI: `https://localhost:8080`
4. API permissions: check **Fantasy Sports**, then **Read**.
5. Create the app. Keep the page with the **Client ID** and **Client Secret** open.

## 3. Add secrets to the repo
Settings → Secrets and variables → Actions → New repository secret:

| Name | Value |
|---|---|
| `YAHOO_CLIENT_ID` | Client ID from step 2 |
| `YAHOO_CLIENT_SECRET` | Client Secret from step 2 |
| `ANTHROPIC_API_KEY` | the same Claude API key your other league sites use |
| `OPENAI_API_KEY` | your OpenAI key, for the AI pictures |
| `PHOTO_KEY` | the text inside `photo-key.txt` |

Optional, under the **Variables** tab:
- `YAHOO_LEAGUE_ID`: the number after `/league/` in your Yahoo league address. Only needed if the league's name doesn't contain "Shiva".
- `CLAUDE_MODEL`: to change which Claude model writes the posts.

## 4. Connect Yahoo (two quick runs)
1. Actions → **Connect Yahoo** → Run workflow, leave the box empty. Open the run; its summary shows a sign-in link.
2. Open the link, sign in, press Agree. You land on a page that won't load. That's expected. Copy the whole address from the address bar.
3. Actions → **Connect Yahoo** → Run workflow again and paste that address into the box. It saves the sign-in to the repo, encrypted with your Client Secret.

## 5. First update
Actions → **Update Shiva Bowl** → Run workflow. The first run pulls every season back to the league's first year on Yahoo, so it takes a few minutes. After that it runs hourly on its own.

## What runs when
- Scores, standings and history refresh every hour. Upload `.github/workflows/live.yml` too: it runs the 10-minute primetime refresh.
- Posts: after each finished week (Tuesday 9am ET or later) the site writes **Winners & losers** (~1000 words), a **Royal decree** from the champ's court (~500, with a picture), and during the regular season **Sacko watch** (~500).
- **Shiva's game of the week**: once Yahoo opens the new fantasy week (Tuesday 9am ET or later, before any games), the Shiva takes Yahoo's closest projected matchup, picks a winner (~800-word post) and locks it. Its tab tracks the game with Yahoo's projections and keeps the Shiva's record.
- **Primetime boxes**: on the day of a night game (kickoff 7pm ET or later) or a holiday game, the Live tab shows the NFL score, who has players in it (starters and bench) and their live Yahoo fantasy points. The Primetime live job refreshes it every 10 minutes from late morning until about 2am ET, and the box comes down within about 10 minutes of the final whistle. The NFL schedule comes from ESPN's public scoreboard; rosters come from Yahoo.
- **Power rankings** (~700 words) and **Points left on the bench** (~500) join the Tuesday batch every week, regular season and playoffs.
- **Trade autopsy** (~500): within an hour of a trade going through on Yahoo. About four weeks later (or at season's end) a **verdict** post (~500) checks what every player in it has scored since. Trades from before the site started are skipped.
- **Draft day** (~1500, two pictures): grades for every manager, posted within an hour of the Yahoo draft finishing. The Draft tab keeps every draft back to year one, with all-time busts and steals. Every finished season also gets a **hindsight draft** post (~1500 words, two pictures) grading that draft against how the season went; they live on the Draft tab, not Live, and the backlog fills in two per run.
- Every post with a picture gets its AI image; every post has a Share button, and links shared in a group chat show the Shiva preview image (`og.png`).
- When the season ends: a **Coronation** post for the new champion (~1000 words) and a **Sacko** ceremony post (~700).
- Off-season: one check a day at noon ET until Yahoo opens the new season.

## Names and merged managers
History follows each Yahoo account automatically, across every team name. After the first update, `data/managers_found.json` lists every account with its nicknames and team names. If someone shows up as an old Yahoo nickname, or one person used two accounts, add them to `data/people.json`:

```json
{"people": [
  {"name": "Mike", "match": ["bigmike77", "2016:4"], "notes": "Drafts kickers in round 9. Still talks about 2019."}
]}
```

`match` takes a Yahoo nickname, a guid, or `season:team_id`. `notes` gives the AI writers material, kept light.

Don't upload over `data/site.json`, `data/posts.json`, `data/seasons/` or `data/yahoo_token.enc` after the first run. The update job writes those.

## Pictures (manager photos + AI images)
Add two more secrets (Settings → Secrets and variables → Actions):

| Name | Value |
|---|---|
| `OPENAI_API_KEY` | your OpenAI key (the same one the Fellowship site uses) |
| `PHOTO_KEY` | the key from `photo-key.txt` |

Upload `photos/photos.tar.enc`. It holds every manager's photo, encrypted: anyone can see the file in the public repo, but only the update job can open it. The plain photos are never committed. Only the finished AI pictures appear on the site, in `data/images/`.

Pictures are made for Winners & losers, Sacko watch, the Coronation and the Sacko ceremony, plus a royal portrait of the reigning champ on the Throne tab. Each picture costs a few cents on OpenAI. To add or change a photo, send it to Claude for a new `photos.tar.enc`.

## Rules & money
Fill in `data/rules.json`: buy-in, each payout in dollars (`champion` can be a number or `"rest"` for whatever is left in the pot), the punishment and any league rules. The Rules & money tab works out this season's winners from Yahoo: weekly high scores (ties split), regular season champion, most regular-season points, rivalries (your week-1 opponent, again in weeks 7 and 14), champion, runner-up and third.

## First run after this update
The first update pulls every past draft and this season's bench lineups week by week, so the first few hourly runs take longer than usual. The site also rewrites the link-preview address in `index.html` to your GitHub Pages address on each run.

## The header picture
The update job makes one AI picture of the whole league (everyone in `photos.tar.enc`) in a trophy room, with the reigning champ on a throne in the middle holding the Shiva, and uses it as the header background. It's made once per reign: when a new champion is crowned, a new one replaces it. To remake it sooner, delete `data/images/header-<season>.jpg` from the repo and run Update Shiva Bowl.
