// Copied from the itou-theme demo page (as it's not part of the theme bundle) with a few improvements:
// https://gip-inclusion.github.io/itou-theme/layout-itou-not-authenticated-test.html
(function codeInputGroup() {
  const codeGroupList = document.querySelectorAll('[data-it-code=group]');
  for (let i = 0, ii = codeGroupList.length; i < ii; i += 1) {
    const thisInputs = [...codeGroupList[i].querySelectorAll('input')];
    const form = codeGroupList[i].closest('form');

    // We submit the form (only once) as soon as every digit/box is filled in.
    let submitted = false;
    const submitIfComplete = function () {
      if (form && !submitted && thisInputs.every((input) => /^\d$/.test(input.value))) {
        submitted = true;
        form.requestSubmit();
      }
    };

    // Spread the digits of `text` over the boxes, starting at box `start`.
    // A full code (pasted or autofilled) always starts at the first box.
    const fillFrom = function (start, text) {
      const digits = text.replace(/\D/g, '');
      if (digits.length >= thisInputs.length) {
        start = 0;
      }
      digits
        .slice(0, thisInputs.length - start)
        .split('')
        .forEach((digit, offset) => {
          thisInputs[start + offset].value = digit;
        });
      thisInputs[Math.min(start + digits.length, thisInputs.length - 1)].focus();
      submitIfComplete();
    };

    thisInputs.forEach((input, index) => {
      input.addEventListener('input', function () {
        // Several characters at once: browser or password manager autofill.
        if (this.value.length > 1) {
          fillFrom(index, this.value);
          return;
        }
        if (this.value && thisInputs[index + 1]) {
          thisInputs[index + 1].focus();
        }
        submitIfComplete();
      });

      input.addEventListener('keydown', function (e) {
        if (e.key === 'Backspace' && !this.value && thisInputs[index - 1]) {
          thisInputs[index - 1].focus();
        }
      });

      input.addEventListener('paste', function (e) {
        e.preventDefault();
        fillFrom(index, e.clipboardData.getData('text') || '');
      });
    });
  }

  // Buttons from the help accordion ("J’ai le code, je le saisis") bring the focus back to the first digit.
  document.querySelectorAll('[data-otp-focus-code]').forEach((button) => {
    button.addEventListener('click', () => {
      const firstInput = document.querySelector('[data-it-code=group] input');
      if (firstInput) {
        firstInput.scrollIntoView({ block: "center" });
        firstInput.focus();
      }
    });
  });
})();
