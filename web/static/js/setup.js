// setup.js — script of setup.html (its own page, not part of index.html).
    document.getElementById("form").addEventListener("submit", async e => {
      e.preventDefault();
      const btn = document.getElementById("btn");
      const err = document.getElementById("error");
      const username = document.getElementById("username").value.trim();
      const password = document.getElementById("password").value;
      const password2 = document.getElementById("password2").value;
      const setup_code = document.getElementById("setup_code").value.trim();

      err.style.display = "none";

      if (password !== password2) {
        err.textContent = "Passwords do not match.";
        err.style.display = "block";
        return;
      }

      btn.disabled = true;

      try {
        const res = await fetch("/setup", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ username, password, setup_code }),
        });
        const data = await res.json();
        if (data.ok) {
          location.href = "/";
        } else {
          err.textContent = data.error || "Setup failed.";
          err.style.display = "block";
          btn.disabled = false;
        }
      } catch {
        err.textContent = "Could not reach the server.";
        err.style.display = "block";
        btn.disabled = false;
      }
    });
