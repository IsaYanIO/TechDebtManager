export default function Footer() {
  return (
    <footer className="site-footer">
      <div className="site-footer-brand">
        <span className="brand-mark site-footer-mark" aria-hidden="true">
          TD
        </span>
        <div>
          <p className="site-footer-name">TechDebtManager</p>
          <p className="site-footer-sub">SonarQube + Semgrep → GigaChat → React</p>
        </div>
      </div>
      <p className="site-footer-copy">
        © {new Date().getFullYear()} TechDebtManager · Технический долг — человеческим
        языком
      </p>
    </footer>
  );
}
