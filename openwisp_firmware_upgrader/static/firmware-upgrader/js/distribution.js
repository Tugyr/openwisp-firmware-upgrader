"use strict";

document.addEventListener("DOMContentLoaded", function () {
  const box = document.getElementById("distribution-progress");
  const stale = document.getElementById("distribution-stale");
  setInterval(function () {
    if (document.hidden) {
      return;
    }
    // a redirect is the login page of an expired session, not the progress
    fetch(box.dataset.url + window.location.search, { redirect: "error" })
      .then(function (response) {
        if (!response.ok) {
          throw new Error(response.statusText);
        }
        return response.text();
      })
      .then(function (html) {
        box.innerHTML = html;
        stale.hidden = true;
      })
      .catch(function () {
        stale.hidden = false;
      });
  }, 5000);
});
