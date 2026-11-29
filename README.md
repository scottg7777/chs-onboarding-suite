# CHS Onboarding Suite

One Render web service that serves both CHS onboarding apps (replaces the two separate services):

| Path | App |
|---|---|
| `/` and `/admin` | Shared admin landing page: one password signs in to both admins |
| `/rcm/...` | RCM Onboarding: wizard links `/rcm/f/<token>`, admin `/rcm/admin`, sync API `/rcm/api/sync/*` |
| `/cred/...` | Cred Implementation: wizard links `/cred/f/<token>`, admin `/cred/admin`, sync API `/cred/api/sync/*` |
| `/f/<token>` | Prefix-less wizard link: 302 to whichever app issued the token |
| `/healthz` | Render health check |

(Live URL and migration notes are filled in below after deploy.)
