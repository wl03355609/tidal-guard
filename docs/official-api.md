# Running tidal-guard on TIDAL's official API

**Short version:** the official API can do everything notify mode needs. It even does part of the matching itself. What could block it is **access**: TIDAL has to let a newly registered app sign users in, and for some developers that has stalled for months. You can only find out by registering an app and trying it, which takes about 10 minutes.

Research date: 2026-12-04. Sources:
- the official OpenAPI spec (`tidal-api-oas.json`, version 2026.12.03.1)
- the official auth SDK (`tidal-music/tidal-sdk-web`, `packages/auth`) and its spec (`tidal-music/tidal-sdk/Auth.md`)
- TIDAL's developer forum (`github.com/orgs/tidal-music/discussions`)

The developer.tidal.com docs pages render only in a browser, so I couldn't read them directly. Facts that depend on them are marked **unconfirmed**.

## What the API offers vs. what tidal-guard uses

| tidal-guard needs | Official API | Scope |
|---|---|---|
| Favorite tracks | `GET /userCollectionTracks/me/relationships/items` | `collection.read` |
| Favorite albums | `GET /userCollectionAlbums/me/relationships/items` | `collection.read` |
| Own playlists | `GET /playlists?filter[owners.id]=me` | `playlists.read` |
| Playlist tracks, in order | `GET /playlists/{id}/relationships/items` | none extra |
| Is a track/album taken down? | `GET /tracks/{id}`, `/albums/{id}` (404 or no `STREAM` in `availability`) | none |
| Lookup by ISRC | `GET /tracks?filter[isrc]=…` | none |
| Artist's albums | `GET /artists/{id}/relationships/albums` | none |
| Title/artist search | `GET /searchResults/{query}/relationships/tracks` / `albums` | `search.read` |
| Account country | `GET /users/me` | `user.read` |
| **New:** TIDAL's own replacement | `GET /tracks/{id}/relationships/replacement` (also on albums) | none |

The last row is new. TIDAL keeps a pointer from an unavailable track to an available alternative. The spec says: *"Replacement is best effort, so an alternative is not always available."* The prototype asks for that pointer first and falls back to tidal-guard's own ISRC and title matching. The Discord message says which method found the replacement.

**Things to watch:**
- `availability` is deprecated in favour of a separate `usageRules` lookup. It keeps working for at least 6 months after deprecation, per the spec's versioning policy. The prototype treats a missing field as "available".
- A forum report (#446, Nov 2026) says `userCollectionAlbums` returned **404** for a third-party app, while playlists worked with the same token. If that happens here, set `watch_favorite_albums = false`. Favorite tracks and playlists still work.
- The spec lists `r_usr` next to `collection.read` on the collection endpoints, and `r_usr` is internal-only. Forum thread #391 asks about this and has no answer. Other developers report reading their collection with `collection.read` alone, so the listing is probably just loose wording.

## Paging and taken-down favorites

- **Paging is cursor-based.** Responses carry `links.next` until there are no more pages. The spec says to follow `next` until it is absent and offers no offset or page-size parameters. `meta.total` is described as possibly approximate. So the short-page problem seen with tidalapi (a page of 96 when 100 were asked for, because hidden tracks are left out) can't stop the read early. The adapter only stops when `next` is missing, and removes duplicate items.
- **Taken-down favorites stay listed.** The spec says: *"By default, TIDAL API returns the resource identifiers originally stored in a collection."* tidalapi's endpoints hide them: in one real library, 1,626 favorites were counted but only 1,568 came back. The official API returned more of them (1,591). Their track details may be missing; the adapter then marks them unavailable.
  - For each one, the adapter asks TIDAL's `replacement` link for the new version. That works on the **first scan**, with no earlier snapshot needed, so it can recover what was already lost.
  - Adding `replaceMedia=items` to a collection request would return the replacements directly. Each item is then marked `REPLACED` or `NOT_REPLACED`.
  - **Unconfirmed** until a real login: whether those stored ids come back without details, or with details but no `STREAM` availability. The adapter handles both. If TIDAL gives no replacement and no details, there's no ISRC to search with, so the item is reported as "removed item #id" with a search link.

## Login (Authorization Code + PKCE)

- Authorize URL: `https://login.tidal.com/authorize`. Parameters: `response_type=code`, `client_id`, `redirect_uri`, `scope`, `code_challenge` (S256), and `code_challenge_method=S256`. Taken from the SDK source.
- Token URL: `https://auth.tidal.com/v1/oauth2/token`, form-encoded.
  - Logging in sends `grant_type=authorization_code` with `code` and `code_verifier`.
  - Refreshing sends `grant_type=refresh_token`.
  - `client_secret` is only added if the app has one. Taken from the SDK source.
- **No device-link login.** The SDK README marks the `link.tidal.com` device flow "only available for TIDAL internally developed applications for now". That rules out the simple flow tidalapi uses.
- **The headless workaround (implemented):** `run login` prints the authorize URL.
  1. The account owner opens it on their phone and signs in.
  2. TIDAL redirects to the registered redirect URI, for example `https://localhost/tidal-callback`. On a phone that page just fails to load, which is fine.
  3. They copy the full address from the address bar and pastes it back.
  4. The script checks `state` and exchanges the code for tokens.
- **Refresh tokens:** an earlier portal bug meant new apps got no refresh token. TIDAL staff said it was fixed (#333). The prototype refuses to finish the login if no refresh token comes back, so it can't fail silently a few hours later. The SDK expects the token to last until a logout or password change. Its exact lifetime is **unconfirmed**.
- **Redirect URI:** it must match the dashboard **byte for byte**, including any trailing `/`. A mismatch gives error 11102 (#288, the one answered thread on this). Developers report both `http://127.0.0.1:…` and `https://…` redirect URIs being accepted at registration.

## Registration and the access gate (the real risk)

- Anyone with a TIDAL account can create an app at developer.tidal.com. They get a Client ID and choose scopes; `collection.read`, `playlists.read`, `user.read` and `search.read` are all "THIRD_PARTY" tier in the spec.
- **However:** several apps registered between Jul and Oct 2026 fail at the very first `/authorize` step with **11102 / GENERIC_ERROR** or **1005**, even with a correct redirect URI. Examples are #337, #371, #375, #396, #407 and #415. Their authors asked TIDAL for "Open API access approval". **None of those threads has a TIDAL reply.**
- Other developers with personal apps (#440, #446, #451) say OAuth worked and they could read their playlists. So it may depend on the app, the account or the date.
- **Rate limits:** not published (#269, unanswered). The prototype honours `Retry-After` on 429 and retries a few times. Notify mode makes a few dozen calls per scan every 6 hours, which is tiny.
- **Terms:** per forum posts quoting the Developer Terms, third-party tools are limited to non-commercial use without written approval. A personal, free tool fits. I couldn't read the terms page itself.

## The 10-minute test that decides it

1. Sign in at developer.tidal.com with any TIDAL account.
2. Create an app. Enable the scopes `user.read collection.read playlists.read search.read`, and add the redirect URI `https://localhost/tidal-callback`.
3. Put the client ID and redirect URI into `[tidal]` in `config.toml`, and set `backend = "official"` and `mode = "notify"`.
4. Run `run login` and open the printed link.
   - **If TIDAL's sign-in page appears, the gate is open.** Finish the login, then run `run scan`.
   - If the page shows error 11102 or 1005 instead, the app is waiting on TIDAL's approval with no timeline. Stay on `tidalapi`, or stop.

## What changes compared with tidalapi

| | tidalapi (current) | Official API (this branch) |
|---|---|---|
| Within TIDAL's terms | Gray area (unofficial client) | Yes |
| Modes | auto / ask / notify | **notify only** (writes not implemented) |
| Login | One `link.tidal.com` code | Open a link, paste the redirect URL back |
| Setup | None | Register an app, which may need TIDAL's approval |
| Replacement matching | ISRC + title/artist | **TIDAL's own replacement link** first, then the same matching |
| Favorite albums | Works | Might 404 (#446) |
| Stability | Breaks when TIDAL changes private endpoints | Versioned, 6-month deprecation notice |

The API does have write endpoints (`collection.write`, `playlists.write`), so auto/ask modes could be ported later. They're left out because notify was all that was needed.
