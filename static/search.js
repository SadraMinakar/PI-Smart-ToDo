(() => {
  const launcher = document.getElementById('task-search-open');
  const backdrop = document.getElementById('task-search-backdrop');
  const closeButton = document.getElementById('task-search-close');
  const form = document.getElementById('task-search-form');
  const input = document.getElementById('task-search-input');
  const status = document.getElementById('task-search-status');
  const results = document.getElementById('task-search-results');

  if (!launcher || !backdrop || !closeButton || !form || !input || !status || !results) {
    return;
  }

  let debounceTimer = null;
  let activeController = null;
  let requestNumber = 0;

  function setStatus(message) {
    status.textContent = message;
  }

  function clearResults() {
    results.replaceChildren();
  }

  function showMessage(message) {
    clearResults();
    const item = document.createElement('li');
    item.className = 'task-search-empty';
    item.textContent = message;
    results.appendChild(item);
  }

  function renderResults(tasks) {
    clearResults();
    if (tasks.length === 0) {
      showMessage('No matching tasks found.');
      return;
    }

    for (const task of tasks) {
      const item = document.createElement('li');
      item.className = 'task-search-result';

      const title = document.createElement('span');
      title.className = 'task-search-result-title';
      title.textContent = task.title || `Untitled task #${task.id}`;

      const categoryName = window.TODO_CATEGORY_NAMES?.[task.category] || task.category;
      const metadata = [categoryName, task.status]
        .filter(Boolean)
        .map(value => String(value));
      if (task.deadline) metadata.push(`Due ${task.deadline}`);

      const details = document.createElement('span');
      details.className = 'task-search-result-meta';
      details.textContent = metadata.join(' · ');

      item.append(title, details);
      results.appendChild(item);
    }
  }

  async function search(query, sequence) {
    if (activeController) activeController.abort();
    activeController = new AbortController();
    const controller = activeController;
    setStatus('Searching…');
    clearResults();

    try {
      const response = await fetch(`/api/tasks/search?q=${encodeURIComponent(query)}`, {
        headers: { Accept: 'application/json' },
        signal: controller.signal,
      });
      const payload = await response.json();
      if (!response.ok) {
        throw new Error(payload.error || `Search failed (HTTP ${response.status}).`);
      }
      if (sequence !== requestNumber) return;

      const matches = Array.isArray(payload.results) ? payload.results : [];
      const total = Number.isFinite(payload.total) ? payload.total : matches.length;
      setStatus(payload.truncated
        ? `Showing ${matches.length} of ${total} matches. Refine your search for more specific results.`
        : `${total} ${total === 1 ? 'match' : 'matches'}.`);
      renderResults(matches);
    } catch (error) {
      if (error.name === 'AbortError' || sequence !== requestNumber) return;
      setStatus('Search could not reach the To-Do server. Check your connection and try again.');
      showMessage(error instanceof Error ? error.message : 'Search failed.');
    }
  }

  function queueSearch(immediate = false) {
    if (debounceTimer) clearTimeout(debounceTimer);
    const sequence = ++requestNumber;
    const query = input.value.trim();
    if (activeController) activeController.abort();

    if (!query) {
      setStatus('Type to search your saved tasks.');
      clearResults();
      return;
    }

    if (query.length > 100) {
      setStatus('Search is limited to 100 characters.');
      clearResults();
      return;
    }

    if (immediate) {
      search(query, sequence);
    } else {
      setStatus('Waiting to search…');
      debounceTimer = setTimeout(() => search(query, sequence), 250);
    }
  }

  function openSearch() {
    backdrop.hidden = false;
    launcher.setAttribute('aria-expanded', 'true');
    window.setTimeout(() => input.focus(), 0);
    if (input.value.trim()) queueSearch(true);
  }

  function closeSearch() {
    backdrop.hidden = true;
    launcher.setAttribute('aria-expanded', 'false');
    if (activeController) activeController.abort();
    launcher.focus();
  }

  launcher.addEventListener('click', openSearch);
  closeButton.addEventListener('click', closeSearch);
  backdrop.addEventListener('click', event => {
    if (event.target === backdrop) closeSearch();
  });
  input.addEventListener('input', () => queueSearch());
  form.addEventListener('submit', event => {
    event.preventDefault();
    queueSearch(true);
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !backdrop.hidden) closeSearch();
  });
  window.addEventListener('todo-categories-updated', () => {
    if (!backdrop.hidden && input.value.trim()) queueSearch(true);
  });
})();
