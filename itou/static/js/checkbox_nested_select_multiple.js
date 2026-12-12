"use strict"
htmx.onLoad(function () {
  const categoryCheckboxes = document.querySelectorAll('[id^=id_group_]');
  const allItemsCheckboxes = document.querySelectorAll('[id^=id_item_]');

  function updateCategoryCheckboxes(categoryId) {
    const categoryCheckbox = document.querySelector(`#id_group_${categoryId}`);
    const categoryItemsCheckboxes = document.querySelectorAll(`[id^=id_item_${categoryId}_]`);

    const checkedCount = Array.from(categoryItemsCheckboxes).filter((checkbox) => checkbox.checked).length;
    categoryCheckbox.checked = checkedCount === categoryItemsCheckboxes.length;
    categoryCheckbox.indeterminate = checkedCount > 0 && checkedCount < categoryItemsCheckboxes.length;
  }

  // Update category checkboxes after the page is loaded
  categoryCheckboxes.forEach((checkbox) => {
    const categoryId = checkbox.id.match(/id_group_(\d+)/)[1];
    updateCategoryCheckboxes(categoryId);
  });

  // Update category checkbox on a click on a thematic checkbox
  allItemsCheckboxes.forEach((checkbox) => checkbox.addEventListener('change', (event) => {
    const categoryId = event.target.id.match(/id_item_(\d+)_/)[1];
    updateCategoryCheckboxes(categoryId);
  }));


  // Update items checkboxes on a click on a category checkbox
  categoryCheckboxes.forEach((categoryCheckbox) => categoryCheckbox.addEventListener('change', (event) => {
    const categoryId = event.target.id.match(/id_group_(\d+)/)[1];
    const categoryItemsCheckboxes = document.querySelectorAll(`[id^=id_item_${categoryId}_]`);

    categoryItemsCheckboxes.forEach((checkbox) => {
      checkbox.checked = event.target.checked;
    });
    updateCategoryCheckboxes(categoryId);
  }));

});
