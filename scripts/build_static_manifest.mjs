import { createHash } from 'node:crypto';
import { promises as fs } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const staticRoot = path.join(root, 'static');
const output = path.join(staticRoot, 'asset-manifest.json');

async function walk(dir, prefix = '') {
  const entries = await fs.readdir(dir, { withFileTypes: true });
  const files = [];
  for (const entry of entries.sort((a, b) => a.name.localeCompare(b.name))) {
    if (entry.name === 'asset-manifest.json') continue;
    const relative = path.join(prefix, entry.name);
    if (entry.isDirectory()) files.push(...await walk(path.join(dir, entry.name), relative));
    else if (/\.(?:css|js|html|json)$/.test(entry.name)) files.push(relative);
  }
  return files;
}

const files = {};
for (const relative of await walk(staticRoot)) {
  const body = await fs.readFile(path.join(staticRoot, relative));
  files[`/static/${relative.replaceAll(path.sep, '/')}`] = {
    bytes: body.length,
    sha256: createHash('sha256').update(body).digest('hex')
  };
}
const manifest = {
  schema_version: 1,
  files
};
await fs.writeFile(output, `${JSON.stringify(manifest, null, 2)}\n`, 'utf8');
console.log(`wrote ${Object.keys(files).length} assets to ${path.relative(root, output)}`);
