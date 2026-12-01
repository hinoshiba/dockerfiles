const fs = require('node:fs');
const path = require('node:path');
const {createRequire} = require('node:module');
const {pipeline} = require('node:stream/promises');
const [npm, cache, seed, tool] = process.argv.slice(2);
const cacache = createRequire(fs.realpathSync(npm))('cacache');
if (!path.isAbsolute(cache)) throw new Error('Expected an absolute npm cache');
pipeline(fs.createReadStream(seed), cacache.put.stream(path.join(cache, '_cacache'),
    'dockerfiles:seed:' + tool, {algorithms: ['sha512']})).catch(() => { process.exitCode = 1; });
