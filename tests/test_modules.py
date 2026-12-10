"""App modules from routes, names from the app's own navigation, shared code by usage."""

from __future__ import annotations

from qap.codegraph import index_repo
from qap.modules import SHARED, build, module_name


def _write(root, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def test_modules_from_routes_labels_and_usage(tmp_path):
    _write(tmp_path, {
        "package.json": '{"name": "shop"}',
        "app/page.js": """
export default function Home() {
  const tiles = [
    { title: 'Order History', icon: <Icon size={28} />, href: '/orders' },
    { title: 'Account Settings', icon: <Icon size={28} />, href: '/settings/profile' },
  ];
  return <nav>{tiles.map(t => <a href={t.href}>{t.title}</a>)}<Link href="/help">Help Center</Link></nav>;
}
""",
        "app/orders/page.js": "import { listOrders } from '../api/orders';\nexport default function Orders() { return listOrders(); }\n",
        "app/orders/OrderRow.js": "export function OrderRow() { return null; }\n",
        "app/settings/profile/page.js": "import { fmt } from '../../lib/fmt';\nexport default function Profile() { return fmt(1); }\n",
        "app/help/page.js": "import { fmt } from '../lib/fmt';\nexport default function Help() { return fmt(2); }\n",
        "app/login/page.js": "export default function Login() { return <input name='email' />; }\n",
        "app/api/orders.js": "export function listOrders() { return []; }\n",
        "app/lib/fmt.js": "export function fmt(x) { return String(x); }\n",
    })
    g = index_repo(tmp_path)
    am = build(g)
    assert am.found
    assert am.by_segment == {"home": "Home", "orders": "Order History", "settings": "Account Settings",
                             "help": "Help Center", "login": "Login"}
    assert module_name(am, ["app/orders/OrderRow.js"]) == "Order History"  # inside the route folder
    assert module_name(am, ["app/api/orders.js"]) == "Order History"  # shared code used by one module
    assert module_name(am, ["app/lib/fmt.js"]) == SHARED  # used by two modules
    assert module_name(am, ["app/settings/profile/page.js", "app/lib/fmt.js"]) == "Account Settings"


def test_repo_without_routes_keeps_folder_modules(tmp_path):
    _write(tmp_path, {"pyproject.toml": "[project]\nname='lib'\n", "src/pkg/money.py": "def split(a, n):\n    return a\n"})
    am = build(index_repo(tmp_path))
    assert not am.found
    assert module_name(am, ["src/pkg/money.py"]) == "pkg"


def test_react_router_routes_point_at_their_screens(tmp_path):
    """A Vite + React Router app: routes come from <Route> tags, not from a src/pages/ folder."""
    _write(tmp_path, {
        "package.json": '{"dependencies": {"react-router-dom": "7", "vite": "8"}}',
        "src/main.jsx": """
import JoinCode from './pages/JoinCode';
import Sessions from './pages/Sessions.jsx';
import Builder from './pages/Builder';
import RequireHost from './RequireHost';
const Lazy = React.lazy(() => import('./pages/Lazy'));
createRoot(el).render(<BrowserRouter><Routes>
  <Route path="/" element={<JoinCode />} />
  <Route path="/host" element={<RequireHost>{(u) => <Sessions user={u} />}</RequireHost>} />
  <Route path="/host/:id" element={<RequireHost>{(u) => <Builder user={u} />}</RequireHost>} />
  <Route path="/lazy" element={<Lazy />} />
  <Route path="*" element={<Navigate to="/" replace />} />
</Routes></BrowserRouter>);
""",
        "src/RequireHost.jsx": "export default function RequireHost({ children }) { return children(1); }\n",
        "src/pages/JoinCode.jsx": "export default function JoinCode() { return null; }\n",
        "src/pages/Sessions.jsx": "export default function Sessions() { return null; }\n",
        "src/pages/Builder.jsx": "export default function Builder() { return null; }\n",
        "src/pages/Lazy.jsx": "export default function Lazy() { return null; }\n",
    })
    g = index_repo(tmp_path)
    routes = {r.path: r.file for r in g.routes}
    assert routes == {"/": "src/pages/JoinCode.jsx", "/host": "src/pages/Sessions.jsx",
                      "/host/:id": "src/pages/Builder.jsx", "/lazy": "src/pages/Lazy.jsx"}, routes
    assert set(build(g).by_segment) == {"home", "host", "lazy"}

