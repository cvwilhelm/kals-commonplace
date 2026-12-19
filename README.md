# Kal's Commonplace

Kal's Commonplace is a personal website for blog posts, photographs, and an About page.

The site is generated with Python. `build.py` reads Markdown files and photographs, then produces static HTML pages styled with CSS.

The published site consists of HTML, CSS, and images. It uses no JavaScript, database, or runtime server.

## Project structure

```text
kals-commonplace/
├── build.py
├── sitecheck.py
├── requirements.txt
├── README.md
├── .gitignore
├── .github/
│   └── workflows/
│       └── deploy.yml
├── assets/
│   └── style.css
├── content/
│   ├── blogs/
│   ├── pages/
│   │   └── about.md
│   └── gallery/
│       ├── photos/
│       └── entries/
└── dist/