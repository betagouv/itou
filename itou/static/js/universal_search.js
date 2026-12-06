"use strict";

// The universal search box and the field of the place (ARIA comboboxes): suggestions from a few characters, at most
// one request every 300 ms and always one for the last text typed; arrows move in the list, Enter picks the option,
// Escape closes the list.
// Why: htmx's throttle and delay share one timer on an element, so they cannot be combined in hx-trigger.
function combobox(form, box, minChars) {
  const list = document.getElementById(box.getAttribute("aria-controls"));
  const options = () => [...list.querySelectorAll("[role=option]")];
  let active = -1;
  let timer = null;
  let lastAt = 0;
  let lastAsked = null;

  const close = () => {
    list.replaceChildren();
    box.setAttribute("aria-expanded", "false");
    box.removeAttribute("aria-activedescendant");
    active = -1;
  };
  const highlight = (index) => {
    const shown = options();
    shown.forEach((option, i) => option.classList.toggle("active", i === index));
    active = index;
    if (index >= 0) {
      box.setAttribute("aria-activedescendant", shown[index].id);
      shown[index].scrollIntoView({ block: "nearest" });
    }
  };

  box.addEventListener("input", () => {
    clearTimeout(timer);
    if (box.value.trim().length < minChars) {
      close();
      lastAsked = null;
      return;
    }
    timer = setTimeout(() => {
      if (box.value === lastAsked) return;
      lastAt = Date.now();
      lastAsked = box.value;
      htmx.trigger(box, "suggest");
    }, Math.max(0, lastAt + 300 - Date.now()));
  });
  box.addEventListener("keydown", (event) => {
    const shown = options();
    if (event.key === "ArrowDown" && shown.length) {
      event.preventDefault();
      highlight((active + 1) % shown.length);
    } else if (event.key === "ArrowUp" && shown.length) {
      event.preventDefault();
      highlight(active <= 0 ? shown.length - 1 : active - 1);
    } else if (event.key === "Enter" && active >= 0) {
      event.preventDefault();
      shown[active].click();
    } else if (event.key === "Escape") {
      close();
    }
  });
  list.addEventListener("htmx:afterSwap", () => {
    active = -1;
    box.setAttribute("aria-expanded", options().length ? "true" : "false");
    // Why: on the home page the box sits low, and the list would open below the bottom of the screen
    const shown = list.firstElementChild;
    if (shown) {
      const below = shown.getBoundingClientRect().bottom - window.innerHeight + 16;
      const room = form.getBoundingClientRect().top - 16;
      if (below > 0 && room > 0) window.scrollBy({ top: Math.min(below, room), behavior: "smooth" });
    }
  });
  document.addEventListener("click", (event) => {
    if (!box.parentElement.contains(event.target)) close();
  });
  return close;
}

htmx.onLoad((target) => {
  target.querySelectorAll("[data-it-universal-search]").forEach((form) => {
    combobox(form, form.querySelector("[name=q]"), 3);
    const where = form.querySelector("[name=where]");
    if (!where) return;
    // The field of the place: typing forgets the place picked; picking one fills the field and searches there.
    const place = form.querySelector("[name=place]");
    const close = combobox(form, where, 2);
    where.addEventListener("input", () => {
      place.value = "";
    });
    document.getElementById(where.getAttribute("aria-controls")).addEventListener("click", (event) => {
      const option = event.target.closest("[data-it-place-id]");
      if (!option) return;
      place.value = option.dataset.itPlaceId;
      where.value = option.dataset.itPlaceLabel;
      close();
      form.requestSubmit();
    });
    // Where a search must happen around a place, the field says so and waits for it.
    const askPlace = form.querySelector("[data-it-ask-place]");
    if (askPlace) {
      const tip = new bootstrap.Tooltip(askPlace, { trigger: "manual" });
      tip.show();
      where.addEventListener("blur", () => tip.hide(), { once: true });
      where.focus();
    }
  });
});
