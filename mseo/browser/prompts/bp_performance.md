Open {url} in a new tab of the Chrome window you are connected to. It is the Performance view of the Business
Profile location {location}. If that address does not show it, open https://business.google.com/locations, and use
only the Performance link of the location whose link carries {location}. Never open another location.
If Google shows "Choose an account", click only the entry whose text is {email}. Never choose another account, never
sign in, sign out or add an account. If {email} is not listed, stop and reply `failed: identity not listed`.

Close any notice or tip with its X. Do not edit, post, reply, verify or change anything on the profile.
Open the date range selector of the Performance view, choose a custom range, and set it to start on {start_long}
({start}) and end on {end_long} ({end}); apply it. If the page cannot show that exact range, stop and reply
`failed: date range not available`.

When the figures for that range are shown, use read_page on the main content of the page (the date range, the
profile interactions with calls, messages, bookings, directions and website clicks, and the profile views with their
Google Search and Google Maps platform split) and save the output exactly as returned, preceded by one line
`URL: <the page URL>`, with the Write tool to `data/inbox/{snapshot}`.
Right after that read_page, run tabs_context_mcp once (do not save its output, and do nothing else in between): Python takes the page's URL from it.

Close the tab you opened and reply with only `saved` or `failed: <reason>`.
