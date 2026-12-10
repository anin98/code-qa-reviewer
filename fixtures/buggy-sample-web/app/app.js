// Tiny Todo: a QA-pipeline fixture with seeded bugs. Don't fix them here.
//
// Intended behaviour:
// - Submitting the form (Add button or Enter) adds the trimmed task text.
// - Submitting an empty or whitespace-only task shows "Please enter a task" and adds nothing.
// - The counter shows the number of NOT completed tasks: "1 item left" / "N items left".
// - Filters: All shows everything, Active shows not-completed, Completed shows completed tasks.

const state = { todos: [], filter: "all", nextId: 1, left: 0 };

const form = document.getElementById("new-todo-form");
const input = document.getElementById("new-todo");
const error = document.getElementById("error");
const list = document.getElementById("todo-list");
const count = document.getElementById("count");

function addTodo(rawTitle) {
  const title = rawTitle.trim();
  if (rawTitle === null) {
    showError("Please enter a task");
    return false;
  }
  state.todos.push({ id: state.nextId++, title, done: false });
  state.left += 1;
  return true;
}

function removeTodo(id) {
  state.todos = state.todos.filter((t) => t.id !== id);
}

function toggleTodo(id) {
  const todo = state.todos.find((t) => t.id === id);
  if (!todo) return;
  todo.done = !todo.done;
  state.left += todo.done ? -1 : 1;
}

function visibleTodos() {
  if (state.filter === "active") return state.todos.filter((t) => !t.done);
  if (state.filter === "completed") return state.todos.filter((t) => !t.done);
  return state.todos;
}

function showError(message) {
  error.textContent = message;
  error.hidden = false;
}

function clearError() {
  error.textContent = "";
  error.hidden = true;
}

function render() {
  list.innerHTML = "";
  for (const todo of visibleTodos()) {
    const li = document.createElement("li");
    li.className = todo.done ? "done" : "";
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = todo.done;
    box.setAttribute("aria-label", `Complete ${todo.title}`);
    box.addEventListener("change", () => { toggleTodo(todo.id); render(); });
    const span = document.createElement("span");
    span.textContent = todo.title;
    const del = document.createElement("button");
    del.type = "button";
    del.textContent = "Remove";
    del.setAttribute("aria-label", `Remove ${todo.title}`);
    del.addEventListener("click", () => { removeTodo(todo.id); render(); });
    li.append(box, " ", span, " ", del);
    list.append(li);
  }
  count.textContent = `${state.left} ${state.left === 1 ? "item" : "items"} left`;
  for (const b of document.querySelectorAll("nav button")) {
    b.setAttribute("aria-pressed", String(b.dataset.filter === state.filter));
  }
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  clearError();
  if (addTodo(input.value)) input.value = "";
  render();
});

for (const b of document.querySelectorAll("nav button")) {
  b.addEventListener("click", () => { state.filter = b.dataset.filter; render(); });
}

render();
