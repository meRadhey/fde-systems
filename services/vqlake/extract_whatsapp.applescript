-- Copyright 2026 Google FDE Systems Authors. All rights reserved.
-- services/vqlake/extract_whatsapp.applescript
-- Deterministic Zero-Virtual-DOM WhatsApp chat extractor for Normal Google Chrome.

on run argv
    set groupTitle to "Business talks only."
    if (count of argv) > 0 then
        set groupTitle to item 1 of argv
    end if

    set jsCode to "(() => { " & ¬
        "const res = { inSidebar: null, inMain: [], mediaUrls: [] }; " & ¬
        "const span = Array.from(document.querySelectorAll(\"span[title]\")).find(s => { " & ¬
        "    const t = s.getAttribute(\"title\") || \"\"; " & ¬
        "    return t.toLowerCase().includes(\"" & groupTitle & "\".toLowerCase()); " & ¬
        "}); " & ¬
        "if (span) { " & ¬
        "    const container = span.closest(\"div[role=\\\"listitem\\\"], div[role=\\\"row\\\"], div[role=\\\"gridcell\\\"][tabindex], div[tabindex]\") || span.parentElement; " & ¬
        "    res.inSidebar = Array.from(container.querySelectorAll(\"span\")).map(s => (s.innerText || s.textContent || \"\").trim()).filter(Boolean); " & ¬
        "} " & ¬
        "const header = document.querySelector(\"#main header\"); " & ¬
        "if (header && (header.innerText || header.textContent || \"\").toLowerCase().includes(\"" & word 1 of groupTitle & "\".toLowerCase())) { " & ¬
        "    const msgNodes = Array.from(document.querySelectorAll(\"#main div[role=\\\"row\\\"], #main .message-in, #main .message-out\")); " & ¬
        "    res.inMain = msgNodes.slice(-50).map(m => (m.innerText || m.textContent || \"\").trim()).filter(Boolean); " & ¬
        "    const imgs = Array.from(document.querySelectorAll(\"#main img[src^=\\\"blob:\\\"], #main img[src^=\\\"data:\\\"]\")); " & ¬
        "    res.mediaUrls = imgs.slice(-20).map(i => i.src); " & ¬
        "} " & ¬
        "return JSON.stringify(res); " & ¬
        "})()"

    tell application "Google Chrome"
        repeat with w in windows
            repeat with t in tabs of w
                if URL of t contains "web.whatsapp.com" then
                    return execute t javascript jsCode
                end if
            end repeat
        end repeat
        return "NO_WA_TAB"
    end tell
end run
