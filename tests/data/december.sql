CREATE TABLE Changes (
        id INTEGER PRIMARY KEY,
        page_version_old_id INTEGER,
        page_version_new_id INTEGER,
        added_text TEXT,
        removed_text TEXT,
        new_image_urls TEXT,
        detected_at TEXT,
        FOREIGN KEY(page_version_old_id) REFERENCES PageVersions(id),
        FOREIGN KEY(page_version_new_id) REFERENCES PageVersions(id)
    );
INSERT INTO "Changes" VALUES(1,2,3,'A loaf of sourdough bread costs Â£5 today, and it is baked in our own stone oven, every single morning.','A loaf of sourdough bread costs Â£4 today, and it is baked in our own stone oven, every single morning.','[]','2026-12-29T06:08:46.362870');
CREATE TABLE CrisisStatus (
            id INTEGER PRIMARY KEY,
            active INTEGER DEFAULT 0,
            activated_at TEXT,
            note TEXT
        );
CREATE TABLE KnowledgeNodes (
            id INTEGER PRIMARY KEY,
            node_hash TEXT UNIQUE,
            payload TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
CREATE TABLE MerkleDeltas (
            id INTEGER PRIMARY KEY,
            site_id INTEGER,
            delta_json TEXT,
            signature TEXT,
            sequence INTEGER DEFAULT 0,
            signer_did TEXT,
            lamport INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(site_id) REFERENCES Sites(id) ON DELETE CASCADE
        );
CREATE TABLE MerkleForest (
            id INTEGER PRIMARY KEY,
            site_id INTEGER,
            tree_root TEXT,
            tree_blob TEXT,
            last_updated TEXT,
            FOREIGN KEY(site_id) REFERENCES Sites(id) ON DELETE CASCADE
        );
CREATE TABLE PageVersions (
        id INTEGER PRIMARY KEY,
        site_id INTEGER,
        page_id INTEGER,
        archived_at TEXT,
        content_text TEXT,
        content_hash TEXT,
        archive_source TEXT,
        signature TEXT,
        content_hash_chain TEXT,
        witness_tx_id TEXT,
        image_urls TEXT, proof_path TEXT, proof_verified INTEGER DEFAULT 0,
        FOREIGN KEY(site_id) REFERENCES Sites(id),
        FOREIGN KEY(page_id) REFERENCES Pages(id)
    );
INSERT INTO "PageVersions" VALUES(1,1,1,'2026-12-29T06:08:41.333910','Bakery
A loaf of sourdough bread costs nothing today, and it is baked in our own stone oven, every single morning.
We are open from eight, Monday to Saturday, and closed on Sunday, so come early.
Second street on the left.
Visit','80d3e3f4b1301f76b2a1ef007cd15903d4fb24ae5bab7b36c3f0e11d5a3e06b7',NULL,'fb0f13011b8c3f8046fdb38453a7fa3acf3d97d201738c9914c99622cf5a78c9ee4931073935c8c9ba0fc49355059081743c22561bd6779c9790ae489d0e5a0e','9281aac607cb8f2197618c8365a1b70e79a8ad5c425b719a7797e53521573fa8',NULL,'[]',NULL,0);
INSERT INTO "PageVersions" VALUES(2,1,2,'2026-12-29T06:08:42.403562','Bakery
A loaf of sourdough bread costs Â£4 today, and it is baked in our own stone oven, every single morning.
We are open from eight, Monday to Saturday, and closed on Sunday, so come early.
Visit','2809a7674c40b6bc8f226b43c4c8bfcc653ae8e4fa95a0bb3439404a6970e691',NULL,'affcfd8d14c817f8fa43563da32e95248d102e57eef41a2d718520c0ff58475f02577d94f916d58781b500484d29e622d2d185070f17b268d938ad1c0b0c320c','4114016cc54225e6a01069e965f8166bbd0b9b80b5d81b9c40199a2f9952e780',NULL,'[]',NULL,0);
INSERT INTO "PageVersions" VALUES(3,1,2,'2026-12-29T06:08:45.368872','Bakery
A loaf of sourdough bread costs Â£5 today, and it is baked in our own stone oven, every single morning.
We are open from eight, Monday to Saturday, and closed on Sunday, so come early.
Visit','1e0adaf68c8a6d035c8edeac99c05b60a01e4d75a4ff8c726074b7ddfc86aaec',NULL,'bfe1336beeb4145b8cf4e238e190e10e0d1a0df2bd9beca9551675b746bfc36f122c712eaad3568ad61f69213044b4efb43f08ec163c326bfd33c00eb5f5ee00','2b8a3827f40b950a954cc705646e2a804735818703ea87a8a002ca288e0bdf8c',NULL,'[]',NULL,0);
CREATE TABLE Pages (
        id INTEGER PRIMARY KEY,
        site_id INTEGER,
        url TEXT,
        normalized_url TEXT UNIQUE,
        status TEXT,
        last_archived TEXT, etag TEXT, last_modified TEXT,
        FOREIGN KEY(site_id) REFERENCES Sites(id) ON DELETE CASCADE
    );
INSERT INTO "Pages" VALUES(1,1,'http://127.0.0.1:1/visit','http://127.0.0.1:1/visit','archived','2026-12-29T06:08:44.352030',NULL,NULL);
INSERT INTO "Pages" VALUES(2,1,'http://127.0.0.1:1','http://127.0.0.1:1/','archived','2026-12-29T06:08:45.368872',NULL,NULL);
CREATE TABLE PreservationMetrics (
            id INTEGER PRIMARY KEY,
            site_id INTEGER,
            knowledge_survival_rate REAL,
            recorded_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(site_id) REFERENCES Sites(id) ON DELETE CASCADE
        );
CREATE TABLE Sites (
        id INTEGER PRIMARY KEY,
        root_url TEXT UNIQUE,
        normalized_root TEXT,
        active INTEGER DEFAULT 1,
        last_crawled TEXT,
        status TEXT,
        robots_txt TEXT,
        crawl_delay INTEGER DEFAULT 1,
        user_agent TEXT
    , cultural_significance_score REAL DEFAULT 0.0);
INSERT INTO "Sites" VALUES(1,'http://127.0.0.1:1','http://127.0.0.1:1',1,'2026-12-29T06:08:46.396935','ok','',1,NULL,0.0);
CREATE INDEX idx_pageversions_page ON PageVersions(page_id, archived_at);
CREATE INDEX idx_pages_site ON Pages(site_id);
