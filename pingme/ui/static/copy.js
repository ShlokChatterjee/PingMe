// Copy buttons: <button data-copy="element-id">. No inline scripts (the page's CSP forbids them).
document.addEventListener("click", function (event) {
  var button = event.target.closest("[data-copy]");
  if (!button) return;
  var source = document.getElementById(button.getAttribute("data-copy"));
  if (!source || !navigator.clipboard) return;
  navigator.clipboard.writeText(source.textContent.trim()).then(function () {
    var label = button.textContent;
    button.textContent = "Copied";
    setTimeout(function () { button.textContent = label; }, 1500);
  });
});

// Dismiss buttons: <button data-dismiss="element-id"> hides that element for this page.
document.addEventListener("click", function (event) {
  var button = event.target.closest("[data-dismiss]");
  if (!button) return;
  var target = document.getElementById(button.getAttribute("data-dismiss"));
  if (target) target.remove();
});
