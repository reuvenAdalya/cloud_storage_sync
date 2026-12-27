# -*- coding: utf-8 -*-
"""The short instructions in the help panel, one page per tab."""

STYLE = """
h3 { margin-top: 12px; margin-bottom: 4px; }
p { margin-top: 2px; margin-bottom: 4px; }
ul { margin-top: 2px; margin-bottom: 4px; -qt-list-indent: 1; }
li { margin-bottom: 3px; }
"""

CATALOG = """
<h3>How it works</h3>
<p>A <b>bucket</b> holds one or more <b>catalogs</b>. A catalog is a folder of
published layers. Every layer keeps its versions, and its <b>permanent
address</b> always shows the latest one.</p>

<h3>1. Destination</h3>
<ul>
<li><b>Bucket</b> and <b>Public URL</b>: the r2.dev address or your own
domain, from the bucket's settings in Cloudflare.</li>
<li><b>Catalog</b>: choose one, or type a new name.</li>
<li><b>Subfolder(s)</b>: optional folders inside the catalog.</li>
<li>The <b>defaults</b> (format, CRS, versioning) apply to every layer that has
no choice of its own.</li>
</ul>

<h3>2. Layers to catalog</h3>
<ul>
<li>Tick the layers to publish. Groups become folders.</li>
<li>Click a format, CRS or versioning to change it for one layer or a whole
group.</li>
<li><b>In catalog</b> shows the layer's latest version, or "new".</li>
<li>Layers in amber are not local files (database, web service): all their
features are downloaded first.</li>
<li><b>Add files / folder / URLs</b> publishes data that is not in the
project.</li>
</ul>

<h3>3. Publish</h3>
<ul>
<li>A layer gets a new version only when its data changed. A changed style
alone only updates the style.</li>
<li>The arrow chooses between <b>Publish and download QLR</b> and <b>Publish
only</b>. The button itself publishes.</li>
<li><b>Copy QLR URL</b>: the address of one QLR file with all the layers of the
catalog.</li>
</ul>

<h3>4. Published in this catalog</h3>
<ul>
<li>Rename, move, renumber or delete, also by dragging. These changes
<b>wait for Publish</b>. <b>Undo last</b> and <b>Discard all</b> take them
back.</li>
<li>Right-click a layer or a version: <b>Copy URL</b>.</li>
<li><b>Check server</b> compares the catalog with the files in the
bucket.</li>
</ul>

<h3>5. Export catalog to project</h3>
<p>Points the project's layers at their copies in the catalog, by groups and
name. Style and labels stay. Layers in edit mode are left alone.</p>
<ul>
<li><b>Replace</b> saves a backup first, then the project file.</li>
<li><b>Save as copy</b> leaves the project file as it is.</li>
</ul>

<h3>Tips</h3>
<ul>
<li>What the attribute table shows is what is published. If Hebrew looks wrong
there, choose the encoding: Layer Properties &rarr; Source &rarr; Data source
encoding.</li>
<li>Layers from the catalog are read-only. Edit the local data and publish
again.</li>
</ul>
"""

SETTINGS = """
<h3>Settings</h3>
<ul>
<li><b>Download boto3</b>: needed once, before the first use. The Catalog tab
opens when it is done.</li>
<li><b>R2_ENDPOINT</b>: https://&lt;account-id&gt;.r2.cloudflarestorage.com,
from Cloudflare &rarr; R2.</li>
<li><b>AWS_ACCESS_KEY_ID</b> and <b>AWS_SECRET_ACCESS_KEY</b>: an R2 API token
that can read and write the bucket. They are kept on this computer as plain
text.</li>
<li><b>AWS_DEFAULT_REGION</b>: "auto" for R2.</li>
<li><b>Save settings</b> keeps them for the next time.</li>
<li><b>Test connection</b> tries the bucket that is typed on the Catalog
tab.</li>
</ul>

<h3>QLR file of the catalog</h3>
<p>One QLR file with all the layers, kept up to date in the catalog. It opens
the whole catalog in QGIS at once. When it is off, Publish only publishes and
<b>Copy QLR URL</b> is not available.</p>
"""

PAGES = [CATALOG, SETTINGS]
