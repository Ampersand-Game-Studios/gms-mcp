## Contributing

### Branch flow
- Open PRs against `dev`
- Maintainers promote changes `dev` -> `pre-release` -> `main`

### Writing and review standards
- Follow [documentation/VOICE_GUIDE.md](documentation/VOICE_GUIDE.md) and [documentation/TERM_LIST.md](documentation/TERM_LIST.md) for docs, CLI help, error messages, MCP tool descriptions, and UI copy.
- Check [documentation/CONTENT_REVIEW_PATH.md](documentation/CONTENT_REVIEW_PATH.md) and [`.github/CODEOWNERS`](.github/CODEOWNERS) for surface ownership and sign-off.
- Record third-party marks or attributions in [NOTICE](NOTICE).
- Report security issues privately via [SECURITY.md](SECURITY.md), not in public issues or PRs.

### Commit & PR summaries
When creating a PR, describe the user-visible change and how it was tested:

```markdown
## Summary
- Brief description of changes

## Test plan
- [ ] Tests pass
```
