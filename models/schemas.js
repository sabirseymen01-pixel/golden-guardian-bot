const mongoose = require('mongoose');

// Grup ve Granüler Yetki Yapısı
const GroupConfigSchema = new mongoose.Schema({
  groupId: { type: String, required: true, unique: true }, // Telegram Grup ID (-100...)
  groupName: { type: String, required: true },
  groupPhotoUrl: { type: String, default: '' },
  settings: {
    welcomeMessage: { type: String, default: "Aramıza hoş geldin! 🎉" },
    buttonText: { type: String, default: "Mini App'e Git" },
    buttonLink: { type: String, default: "https://t.me/GoldenMatchBot" },
    mediaUrl: { type: String, default: '' },
    announcementButtonText: { type: String, default: "🛡️ Golden Panel" },
    announcementButtonLink: { type: String, default: "https://golden-guardian-bot.onrender.com/" },
    scheduledButtonText: { type: String, default: '' },
    scheduledButtonLink: { type: String, default: '' },
    isLocked: { type: Boolean, default: false }
  },
  staffPermissions: [{
    adminId: String, // Admin Telegram ID
    adminUsername: String,
    canBan: { type: Boolean, default: false },
    canMute: { type: Boolean, default: false },
    canLock: { type: Boolean, default: false }
  }]
}, { timestamps: true });

// Gruba Özel Canlı Sohbet Akışı (Metin, Görsel, Video, MP3, Duyuru)
const LiveChatMessageSchema = new mongoose.Schema({
  messageId: { type: String, required: true, index: true },
  groupId: { type: String, required: true, index: true },
  sender: { type: String, default: 'Üye' },
  senderId: { type: String, default: '' },
  direction: { type: String, enum: ['incoming', 'outgoing'], default: 'incoming' },
  text: { type: String, default: '' },
  mediaKind: { type: String, default: '' }, // photo | video | audio | document | ''
  mediaUrl: { type: String, default: '' },
  mediaName: { type: String, default: '' },
  buttonText: { type: String, default: '' },
  buttonLink: { type: String, default: '' },
  pinned: { type: Boolean, default: false },
  timestamp: { type: String, default: '' },
  createdAt: { type: Date, default: Date.now }
});

// Canlı Medya Dosya Kayıtları (Görsel / Video / MP3)
const LiveMediaAssetSchema = new mongoose.Schema({
  mediaId: { type: String, required: true, unique: true },
  groupId: { type: String, default: '' },
  filename: { type: String, required: true },
  contentType: { type: String, default: 'application/octet-stream' },
  kind: { type: String, default: 'document' }, // photo | video | audio | document
  url: { type: String, default: '' },
  sizeBytes: { type: Number, default: 0 },
  createdAt: { type: Date, default: Date.now }
});

// Şeffaf Adli Sicil ve Audit Log Şeması (Kim ne yaptıysa)
const SystemLogSchema = new mongoose.Schema({
  groupId: { type: String, required: true },
  groupTitle: { type: String, default: '' },
  adminId: { type: String, required: true },
  adminUsername: { type: String, required: true },
  action: { type: String, required: true }, // BAN, MUTE, LOCK, ANNOUNCEMENT, SCHEDULE, etc.
  targetUser: { type: String, default: 'N/A' },
  details: { type: String, default: '' },
  timestamp: { type: Date, default: Date.now }
});

const GroupConfig = mongoose.model('GroupConfig', GroupConfigSchema);
const LiveChatMessage = mongoose.model('LiveChatMessage', LiveChatMessageSchema);
const LiveMediaAsset = mongoose.model('LiveMediaAsset', LiveMediaAssetSchema);
const SystemLog = mongoose.model('SystemLog', SystemLogSchema);

module.exports = { GroupConfig, LiveChatMessage, LiveMediaAsset, SystemLog };
