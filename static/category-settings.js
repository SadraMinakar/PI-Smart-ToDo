(() => {
  const launcher = document.getElementById('category-settings-open');
  const backdrop = document.getElementById('category-settings-backdrop');
  const closeButton = document.getElementById('category-settings-close');
  const form = document.getElementById('category-settings-form');
  const list = document.getElementById('category-settings-list');
  const status = document.getElementById('category-settings-status');
  const saveButton = document.getElementById('category-settings-save');

  if (!launcher || !backdrop || !closeButton || !form || !list || !status || !saveButton) {
    return;
  }

  let categories = [];
  let previousFocus = null;
  saveButton.disabled = true;

  function setStatus(message, isError = false) {
    status.textContent = message;
    status.classList.toggle('category-settings-error', isError);
  }

  function applyCategories(nextCategories, refreshApp = true) {
    categories = nextCategories;
    const labels = Object.create(null);
    for (const category of categories) {
      labels[category.id] = category.name;
      if (window.TODO_CATEGORY_LIMITS) {
        window.TODO_CATEGORY_LIMITS[category.id] = category.task_limit;
      }
      if (window.TODO_CATEGORY_COLORS) {
        window.TODO_CATEGORY_COLORS[category.id] = category.color;
      }
    }
    window.TODO_CATEGORY_NAMES = labels;
    window.TODO_CATEGORY_CONFIG = categories;
    window.dispatchEvent(new CustomEvent('todo-categories-updated', { detail: categories }));
    if (refreshApp && typeof window.TODO_REFRESH_TASKS === 'function') {
      window.TODO_REFRESH_TASKS();
    }
  }

  function renderCategories() {
    list.replaceChildren();
    for (const category of categories) {
      const row = document.createElement('div');
      row.className = 'category-settings-row';
      row.dataset.categoryId = category.id;

      const nameLabel = document.createElement('label');
      nameLabel.className = 'category-settings-name-label';
      nameLabel.textContent = category.is_custom ? 'Extra category' : 'Category name';

      const nameInput = document.createElement('input');
      nameInput.type = 'text';
      nameInput.required = true;
      nameInput.maxLength = 32;
      nameInput.autocomplete = 'off';
      nameInput.value = category.name;
      nameInput.setAttribute('aria-label', `Display name for ${category.name}`);

      const idHint = document.createElement('small');
      idHint.textContent = `${category.id} · fixed ID; saved tasks stay linked`;
      nameLabel.append(nameInput, idHint);

      const colorLabel = document.createElement('label');
      colorLabel.className = 'category-settings-color-label';
      colorLabel.textContent = 'Color';
      const colorInput = document.createElement('input');
      colorInput.type = 'color';
      colorInput.value = category.color;
      colorInput.setAttribute('aria-label', `Color for ${category.name}`);
      colorLabel.appendChild(colorInput);

      row.append(nameLabel, colorLabel);
      list.appendChild(row);
    }
    saveButton.disabled = categories.length === 0;
  }

  async function requestCategories(method = 'GET', body = undefined) {
    const response = await fetch('/api/categories', {
      method,
      headers: body ? { Accept: 'application/json', 'Content-Type': 'application/json' } : { Accept: 'application/json' },
      body: body ? JSON.stringify(body) : undefined,
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(payload.error || `Category request failed (HTTP ${response.status}).`);
    }
    if (!Array.isArray(payload.categories)) {
      throw new Error('The server returned an invalid category list.');
    }
    return payload.categories;
  }

  async function loadCategories() {
    setStatus('Loading your categories…');
    try {
      applyCategories(await requestCategories(), true);
      renderCategories();
      setStatus('Edit names or colors, then save. The original categories cannot be removed.');
    } catch (error) {
      setStatus(error instanceof Error ? error.message : 'Could not load categories.', true);
    }
  }

  function openSettings() {
    previousFocus = document.activeElement;
    backdrop.hidden = false;
    launcher.setAttribute('aria-expanded', 'true');
    const firstInput = list.querySelector('input');
    (firstInput || closeButton).focus();
    if (categories.length === 0) loadCategories();
  }

  function closeSettings() {
    backdrop.hidden = true;
    launcher.setAttribute('aria-expanded', 'false');
    if (previousFocus && typeof previousFocus.focus === 'function') previousFocus.focus();
    else launcher.focus();
  }

  launcher.addEventListener('click', openSettings);
  closeButton.addEventListener('click', closeSettings);
  backdrop.addEventListener('click', event => {
    if (event.target === backdrop) closeSettings();
  });

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (saveButton.disabled) return;

    const editedCategories = Array.from(list.querySelectorAll('.category-settings-row')).map(row => ({
      id: row.dataset.categoryId,
      name: row.querySelector('input[type="text"]').value,
      color: row.querySelector('input[type="color"]').value,
    }));

    saveButton.disabled = true;
    setStatus('Saving category settings…');
    try {
      applyCategories(await requestCategories('PUT', { categories: editedCategories }), true);
      renderCategories();
      setStatus('Saved. Existing tasks remain attached to their original category IDs.');
    } catch (error) {
      setStatus(error instanceof Error ? error.message : 'Could not save category settings.', true);
    } finally {
      saveButton.disabled = categories.length === 0;
    }
  });

  document.addEventListener('keydown', event => {
    if (backdrop.hidden) return;
    if (event.key === 'Escape') {
      closeSettings();
      return;
    }
    if (event.key !== 'Tab') return;
    const focusable = Array.from(backdrop.querySelectorAll('button:not(:disabled), input:not(:disabled)'))
      .filter(element => element.offsetParent !== null);
    if (focusable.length === 0) return;
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  });

  loadCategories();
})();
