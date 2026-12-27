// login.js — script of login.html (its own page, not part of index.html).
    // Read ?next= from the URL so we can redirect back after login.
    // Only same-site paths: no "//host", "/\\host" or "javascript:" targets.
    const params = new URLSearchParams(location.search);
    const rawNext = params.get("next") || "/";
    const next = /^\/(?![\/\\])/.test(rawNext) ? rawNext : "/";

    if (params.get("expired") === "1") {
      const err = document.getElementById("error");
      err.textContent = "Your session expired due to inactivity. Please sign in again.";
      err.style.display = "block";
    }

    document.getElementById("form").addEventListener("submit", async e => {
      e.preventDefault();
      const btn = document.getElementById("btn");
      const err = document.getElementById("error");
      btn.disabled = true;
      err.style.display = "none";

      try {
        const res = await fetch("/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            username: document.getElementById("username").value.trim(),
            password: document.getElementById("password").value,
          }),
        });
        const data = await res.json();
        if (data.ok) {
          location.href = next;
        } else {
          err.textContent = data.error || "Login failed.";
          err.style.display = "block";
          btn.disabled = false;
        }
      } catch {
        err.textContent = "Could not reach the server.";
        err.style.display = "block";
        btn.disabled = false;
      }
    });
